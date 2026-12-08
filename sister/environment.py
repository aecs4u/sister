"""Load SISTER's shared and app-owned environment profile."""

from __future__ import annotations

from pathlib import Path

from aecs4u_domain.config import load_environment_profile


def load_environment() -> str:
    """Load the selected four-environment profile and return its canonical name."""
    profile = load_environment_profile(
        Path(__file__).resolve().parents[1],
        workspace_prefixes=("SISTER_",),
    )
    return profile.environment


CURRENT_ENVIRONMENT = load_environment()
