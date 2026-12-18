"""Load SISTER's shared and app-owned environment profile."""

from __future__ import annotations

from pathlib import Path

from aecs4u_domain.config import SHARED_ENVIRONMENT_KEYS, load_environment_profile

# Google OAuth client kept in the workspace .env: the per-user Drive connection (google_drive_oauth) and the
# company Drive share fall back to it when SISTER_GOOGLE_DRIVE_* / GDRIVE_* are not set.
WORKSPACE_KEYS = frozenset(SHARED_ENVIRONMENT_KEYS) | {"GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"}


def load_environment() -> str:
    """Load the selected four-environment profile and return its canonical name."""
    profile = load_environment_profile(
        Path(__file__).resolve().parents[1],
        workspace_keys=WORKSPACE_KEYS,
        workspace_prefixes=("SISTER_",),
    )
    return profile.environment


CURRENT_ENVIRONMENT = load_environment()
