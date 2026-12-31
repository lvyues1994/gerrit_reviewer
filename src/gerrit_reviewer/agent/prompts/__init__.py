"""Versioned prompt files: role (first.md / follow_up.md), standards.md and the diff format."""

from __future__ import annotations

from importlib import resources


def load_prompt(version: str, name: str) -> str:
    path = resources.files(__package__).joinpath(version, f"{name}.md")
    if not path.is_file():
        raise FileNotFoundError(f"prompt {name!r} not found for prompt version {version!r}")
    return path.read_text(encoding="utf-8").strip()


def system_prompt(version: str, *, follow_up: bool, language: str) -> str:
    parts = [
        load_prompt(version, "follow_up" if follow_up else "first"),
        load_prompt(version, "standards"),
        load_prompt(version, "format_transitional" if follow_up else "format_numbered"),
        f"Write the summary, comments and replies in {language}.",
    ]
    return "\n\n".join(parts) + "\n"
