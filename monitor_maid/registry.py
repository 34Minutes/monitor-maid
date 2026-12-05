"""Models the wrapper can start in any input box.

Ollama contributes each installed model. Grok contributes each model reported
by `grok models`, or one default Grok entry when that list is empty. Claude
contributes the aliases the Claude Code CLI accepts, and Gemini the aliases of the Gemini CLI. The session name and the
history stay on the wrapper session; a box only chooses which of these models
runs there.
"""

from __future__ import annotations

from dataclasses import dataclass


CLAUDE_MODELS = ("sonnet", "opus", "haiku", "fable")
# Aliases the Gemini CLI `--model` flag accepts (0.72.0). auto picks per request.
GEMINI_MODELS = ("auto", "pro", "flash", "flash-lite")


@dataclass(frozen=True)
class RegisteredModel:
    """One choice in a lane's model menu."""

    key: str
    backend: str
    model: str
    label: str


def build_registry(ollama_names: list[str], grok_names: list[str]) -> list[RegisteredModel]:
    """Every model the wrapper currently knows about, in menu order."""
    models: list[RegisteredModel] = []
    seen: set[str] = set()

    def add(model: RegisteredModel) -> None:
        if model.key in seen:
            return
        seen.add(model.key)
        models.append(model)

    for name in ollama_names:
        cleaned = name.strip()
        if cleaned:
            add(
                RegisteredModel(
                    key=f"ollama:{cleaned}",
                    backend="ollama",
                    model=cleaned,
                    label=f"Ollama · {cleaned}",
                )
            )
    grok_cleaned = [name.strip() for name in grok_names if name.strip()]
    if grok_cleaned:
        for name in grok_cleaned:
            add(
                RegisteredModel(
                    key=f"grok:{name}",
                    backend="grok",
                    model=name,
                    label=f"Grok · {name}",
                )
            )
    else:
        add(RegisteredModel(key="grok:", backend="grok", model="", label="Grok"))
    for name in CLAUDE_MODELS:
        add(
            RegisteredModel(
                key=f"claude:{name}",
                backend="claude",
                model=name,
                label=f"Claude · {name}",
            )
        )
    for name in GEMINI_MODELS:
        add(
            RegisteredModel(
                key=f"gemini:{name}",
                backend="gemini",
                model=name,
                label=f"Gemini · {name}",
            )
        )
    return models


def model_by_key(models: list[RegisteredModel], key: str) -> RegisteredModel | None:
    for model in models:
        if model.key == key:
            return model
    return None
