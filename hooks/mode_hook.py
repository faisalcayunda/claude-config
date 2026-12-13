#!/usr/bin/env python3
"""Dual-mode context from the main session model.

SessionStart carries the model, PostModelSwitch carries to_model, and the user
can force a mode from the prompt with [ORCH] or [ENG]. State is per session so
two sessions running in parallel do not overwrite each other. Maps the model
against the settings.json aliases, never against provider model names.
"""
import json
import sys
from pathlib import Path

ROOT = Path.home() / ".claude"
STATE_DIR = ROOT / "state" / "mode"
LEGACY_STATE = ROOT / "state" / "mode.json"
ORCH, ENG = "[MODE: ORCHESTRATOR]", "[MODE: ENGINEERING]"


def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def alias_for(model):
    """Return the settings alias whose configured target matches model."""
    if not model or model == "default":
        return "opus"
    aliases = load(ROOT / "settings.json").get("modelAliases") or {}
    for alias, target in aliases.items():
        if target == model:
            return alias
    low = model.lower()
    return "opus" if "opus" in low else "sonnet" if "sonnet" in low else "haiku"


def state_path(session_id):
    return STATE_DIR / f"{session_id or 'default'}.json"


def save(path, base_mode, turn_override, model):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "base_mode": base_mode,
        "turn_override": turn_override,
        "model": model,
    }))


def load_source():
    try:
        return json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}


def emit(line, event):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": line}}))


def base_mode_for(model):
    return "opus" if alias_for(model) == "opus" else "sonnet"


def main():
    payload = load_source()
    event = payload.get("hook_event_name", "")
    session_id = payload.get("session_id") or ""
    state_file = state_path(session_id)
    saved = load(state_file)

    LEGACY_STATE.unlink(missing_ok=True)

    if event == "SessionStart":
        model = payload.get("model") or saved.get("model") or ""
        base = base_mode_for(model)
        save(state_file, base, None, model)
        emit(ORCH if base == "opus" else ENG, event)
    elif event == "PostModelSwitch":
        model = payload.get("to_model") or ""
        base = base_mode_for(model)
        save(state_file, base, None, model)
        emit(ORCH if base == "opus" else ENG, event)
    elif event == "UserPromptSubmit":
        text = (payload.get("prompt") or "").strip()
        if text.startswith("[ORCH]"):
            override = "opus"
        elif text.startswith("[ENG]"):
            override = "sonnet"
        else:
            override = None
        base = saved.get("base_mode") or "opus"
        save(state_file, base, override, saved.get("model") or "")
        emit(ORCH if (override or base) == "opus" else ENG, event)


if __name__ == "__main__":
    main()
