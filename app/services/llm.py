"""Minimal LLM provider.

Single purpose: hand back a configured Chat model for the loan-support tool.
Mirrors the ai-chatbot ``nodes/llm.py`` setup (langchain + OpenAI) but kept to
the one model this service actually uses. Built lazily so importing the module
never requires an API key (keeps unit tests offline).
"""

from __future__ import annotations

from functools import lru_cache

from langchain_openai import ChatOpenAI

from app.core.config import get_settings


@lru_cache
def get_llm() -> ChatOpenAI:
    """Return a cached ``gpt-4o-mini`` chat model."""

    settings = get_settings()
    kwargs: dict[str, object] = {
        "model": "gpt-4o-mini",
        "temperature": 0.1,
        "max_tokens": 2048,
    }
    if settings.openai_api_key:
        kwargs["api_key"] = settings.openai_api_key
    return ChatOpenAI(**kwargs)
