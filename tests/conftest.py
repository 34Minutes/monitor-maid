"""Shared test setup."""

import pytest

from monitor_maid import ollama_client
from monitor_maid.ollama_client import OllamaClient

REAL_SHOW = OllamaClient._show


@pytest.fixture(autouse=True)
def _no_ollama_lookups(monkeypatch):
    """Tests never ask a real Ollama for model details. Models hold a large context."""
    monkeypatch.setattr(
        OllamaClient, "_show", lambda self, model: {"parameters": "num_ctx 131072"}
    )
    monkeypatch.setattr(ollama_client, "_context_cache", {})
