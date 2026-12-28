#!/bin/sh
set -eu
test -n "${NGROK_AUTHTOKEN:-}" || { echo "NGROK_AUTHTOKEN is required" >&2; exit 2; }
test -n "${NGROK_DOMAIN:-}" || { echo "NGROK_DOMAIN is required" >&2; exit 2; }
test -n "${NGROK_ALLOWED_DOMAIN:-}" || { echo "NGROK_ALLOWED_DOMAIN is required" >&2; exit 2; }
case "$NGROK_ALLOWED_DOMAIN" in *[!A-Za-z0-9.-]*|'') echo "NGROK_ALLOWED_DOMAIN must be a DNS domain" >&2; exit 2 ;; esac
sed "s/__NGROK_ALLOWED_DOMAIN__/$NGROK_ALLOWED_DOMAIN/g" /etc/ngrok/policy.yml >/tmp/policy.yml
exec ngrok http panel:8720 --authtoken "$NGROK_AUTHTOKEN" --domain "$NGROK_DOMAIN" \
  --traffic-policy-file /tmp/policy.yml --web-addr 0.0.0.0:4040
