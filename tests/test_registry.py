"""The wrapper registers Ollama, Grok, Claude and Gemini models for every input box."""

from monitor_maid.registry import CLAUDE_MODELS, GEMINI_MODELS, build_registry, model_by_key


def test_registry_lists_every_backend():
    models = build_registry(["llama3.2", "arete-27b"], ["grok-4.7"])
    labels = [model.label for model in models]
    assert labels == [
        "Ollama · llama3.2",
        "Ollama · arete-27b",
        "Grok · grok-4.7",
        *[f"Claude · {name}" for name in CLAUDE_MODELS],
        *[f"Gemini · {name}" for name in GEMINI_MODELS],
    ]
    gemini = model_by_key(models, "gemini:flash")
    assert gemini is not None and gemini.backend == "gemini"
    claude = model_by_key(models, "claude:sonnet")
    assert claude is not None
    assert claude.backend == "claude"
    assert claude.model == "sonnet"


def test_missing_grok_list_still_registers_grok():
    models = build_registry([], [])
    assert models[0].key == "grok:"
    assert models[0].label == "Grok"
    assert any(model.backend == "claude" for model in models)
