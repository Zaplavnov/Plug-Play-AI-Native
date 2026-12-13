"""Chat model for the agent, reached through an OpenAI-compatible API."""

from langchain_openai import ChatOpenAI


def make_model(name: str) -> ChatOpenAI:
    # Chat Completions is what OpenAI-compatible servers implement; the
    # Responses API is not available on most of them.
    return ChatOpenAI(model=name, use_responses_api=False)
