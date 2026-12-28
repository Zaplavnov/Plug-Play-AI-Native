"""Publish a running demo on its own origin through the local ngrok agent."""

import json
import os
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit, urlunsplit


class DemoAccessError(Exception):
    pass


def demo_address(url):
    address = urlsplit(url)
    if (address.scheme != "http" or address.hostname not in {"127.0.0.1", "localhost"}
            or address.username is not None or not address.port):
        raise DemoAccessError("У демо должен быть локальный HTTP-адрес с портом.")
    return address


def demo_ready(address, assistant_path="/ai"):
    try:
        host = os.environ.get("PNP_DEMO_HOST", "127.0.0.1")
        with closing(HTTPConnection(host, address.port, timeout=1)) as connection:
            connection.request("GET", f"{assistant_path}/health")
            response = connection.getresponse()
            content_type = response.headers.get_content_type()
            if response.status != 200 or content_type != "application/json":
                return False
            health = json.loads(response.read())
            return isinstance(health, dict) and health.get("status") == "ok" and isinstance(health.get("tools"), list)
    except (OSError, HTTPException, ValueError):
        return False


def agent_request(method, path, payload=None):
    api = urlsplit(os.environ.get("PNP_NGROK_API_URL", "http://127.0.0.1:4040"))
    if api.scheme != "http" or not api.hostname or api.port is None:
        raise DemoAccessError("PNP_NGROK_API_URL должен быть HTTP адресом с портом.")
    try:
        with closing(HTTPConnection(api.hostname, api.port, timeout=8 if payload else 1)) as connection:
            if payload is None:
                connection.request(method, path)
            else:
                connection.request(method, path, json.dumps(payload), {"Content-Type": "application/json"})
            response = connection.getresponse()
            body = response.read()
    except (OSError, HTTPException) as error:
        raise DemoAccessError(f"API ngrok недоступен по адресу {api.hostname}:{api.port}.") from error
    if response.status in {204, 404}:
        return None
    try:
        result = json.loads(body)
    except ValueError as error:
        raise DemoAccessError("ngrok вернул некорректный ответ.") from error
    if response.status not in {200, 201}:
        details = result.get("details", {}).get("err") or result.get("msg") or response.reason
        raise DemoAccessError(f"ngrok отклонил запрос: {details}")
    return result


def endpoint_name(project_id):
    return f"pnp-public-demo-{project_id}"


def public_url(project_id, address, *, publish=False):
    name = endpoint_name(project_id)
    path = f"/api/endpoints/{name}"
    upstream_host = os.environ.get("PNP_DEMO_UPSTREAM_HOST", "127.0.0.1")
    upstream = f"http://{upstream_host}:{address.port}"
    endpoint = agent_request("GET", path)
    if publish and (endpoint is None or endpoint["upstream"]["url"] != upstream):
        if endpoint is not None:
            agent_request("DELETE", path)
        agent_request("POST", "/api/endpoints", {
            "name": name,
            "upstream": {"url": upstream},
            "traffic_policy": {"on_http_request": [
                {"actions": [{"type": "oauth", "config": {"provider": "google"}}]},
                *([{"expressions": [
                    f"!actions.ngrok.oauth.identity.email.endsWith('@{os.environ['NGROK_ALLOWED_DOMAIN']}')"
                ], "actions": [{"type": "deny", "config": {"status_code": 403}}]}]
                  if os.environ.get("NGROK_ALLOWED_DOMAIN") else []),
                {"actions": [{"type": "add-headers", "config": {
                    "headers": {"host": f"{upstream_host}:{address.port}"}
                }}]},
            ]},
        })
        endpoint = agent_request("GET", path)
    if endpoint is None or endpoint["upstream"]["url"] != upstream:
        return None
    public = urlsplit(endpoint["url"])
    if public.scheme != "https" or not public.hostname or public.username is not None:
        raise DemoAccessError("ngrok не вернул внешний HTTPS-адрес.")
    return urlunsplit((public.scheme, public.netloc, address.path or "/", address.query, address.fragment))


def close_public_demo(project_id):
    agent_request("DELETE", f"/api/endpoints/{endpoint_name(project_id)}")
