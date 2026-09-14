"""A pasted description — Grok Bot and anything else without an export (v4.1 §33.1).

Metadata only: this source has no home to scan and no candidates to preview. The run
path is special-cased in the orchestrator (:func:`agentdesk.runtime.importer.describe`)
— the text becomes the project's goal and the Administrator plans the team from it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import Bundle, Options, ScanResult

ID = "describe"
NAME = "Grok Bot / a description"
BLURB = "Paste each bot's name, purpose, routines and tools — the Administrator rebuilds the team here."

#: What the project's goal is prefixed with (§33.3).
GOAL_PREFIX = "Imported from a description (Grok Bot or similar): "
#: The goal column is unbounded, but a prompt is not; a pasted chat is capped here.
MAX_TEXT = 40_000


def default_home() -> Path | None:
    return None


def home(override: str = "") -> Path | None:
    return None


def available(override: str = "") -> dict[str, Any]:
    return {"found": True, "home": None, "note": "Paste a description", "candidates": None}


def scan(path: str = "") -> ScanResult:
    return ScanResult(source=ID, home=None, found=True, note="Paste a description instead of scanning.")


def manifest(candidate_id: str, options: Options | None = None, path: str = "") -> dict[str, Any] | None:
    return None


def load(candidate_id: str, options: Options | None = None, path: str = "") -> Bundle | None:
    return None
