"""Chat model for the agent, reached through an OpenAI-compatible API."""

import os

from langchain_openai import ChatOpenAI


def make_model(name: str, base_url: str | None = None) -> ChatOpenAI:
    # Chat Completions is what OpenAI-compatible servers implement; the
    # Responses API is not available on most of them.
    # OPENAI_REASONING_EFFORT (low, medium, high) is passed on for models that reason before answering.
    effort = os.environ.get("OPENAI_REASONING_EFFORT") or None
    return ChatOpenAI(model=name, base_url=base_url, use_responses_api=False, reasoning_effort=effort)
