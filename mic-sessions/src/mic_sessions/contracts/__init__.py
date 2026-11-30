"""Proposal contracts of Define and Design next, packaged so every project's agents receive them.

The markdown files here are the single source; `docs/` links to them.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Literal

Contract = Literal["issue-definitions", "project-definitions"]


@cache
def load(name: Contract) -> str:
    return (Path(__file__).parent / f"{name}.md").read_text(encoding="utf-8")
