"""Per-user Google Drive OAuth for SISTER.

Each SISTER account connects its own Google account. Refresh tokens are encrypted
with the stable SISTER session secret and stored separately from the shared
company Drive credentials used by reports and unit dossiers.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import httpx
from aecs4u_auth.integrations.google import (
    GoogleOAuthConfig,
    GoogleOAuthTokenBase,
    build_credentials,
    decrypt_token,
    get_token_async,
    refresh_if_needed_async,
    revoke_token_async,
    save_token_async,
    sign_state,
    verify_state,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Field

from . import database

logger = logging.getLogger("sister")

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
SCOPES = ["openid", "email", DRIVE_SCOPE]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"


class UserGoogleDriveToken(GoogleOAuthTokenBase, table=True):
    """One Google Drive grant per SISTER identity, including Clerk string IDs."""

    __tablename__ = "user_google_drive_token"

    user_id: str = Field(primary_key=True, max_length=255)


router = APIRouter(tags=["google-drive-oauth"])


async def _get_db() -> AsyncIterator[Any]:
    async with database._get_session_factory()() as session:
        yield session


async def _current_user(request: Request):
    # Reuse SISTER's auth dependency, including its Clerk-session fallback.
    from .web import _require_auth

    user = await _require_auth(request)
    user_id = _user_id(user)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _user_id(user: Any) -> str:
    value = getattr(user, "id", None) or getattr(user, "clerk_id", None) or getattr(user, "sub", None)
    return str(value or "").strip()


def _client_pair() -> tuple[str, str]:
    """Client ID and secret from one source: the SISTER client if its ID is set, else the shared Google client.

    Never mixes the two (a SISTER ID with the shared secret fails only at Google's token exchange).
    """
    sister_id = os.getenv("SISTER_GOOGLE_DRIVE_CLIENT_ID", "").strip()
    if sister_id:
        return sister_id, os.getenv("SISTER_GOOGLE_DRIVE_CLIENT_SECRET", "").strip()
    return os.getenv("GOOGLE_CLIENT_ID", "").strip(), os.getenv("GOOGLE_CLIENT_SECRET", "").strip()


def _oauth_config(request: Request) -> GoogleOAuthConfig:
    client_id, client_secret = _client_pair()
    # Staging and production share the same database, so OAuth token encryption
    # must use a stable SISTER-wide secret rather than an environment-specific
    # browser-session key.
    secret_key = os.getenv("SISTER_GOOGLE_DRIVE_TOKEN_SECRET", "").strip()
    if not client_id or not client_secret or not secret_key:
        raise HTTPException(status_code=503, detail="Google Drive OAuth is not configured")
    redirect_uri = os.getenv("SISTER_GOOGLE_DRIVE_REDIRECT_URI", "").strip() or None
    return GoogleOAuthConfig(
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
        secret_key=secret_key,
        redirect_uri=redirect_uri,
    )


def _redirect_uri(request: Request, config: GoogleOAuthConfig) -> str:
    return config.redirect_uri or f"{str(request.base_url).rstrip('/')}/auth/google/drive/callback"


@router.get("/auth/google/drive/connect")
async def connect_google_drive(request: Request, user=Depends(_current_user)):
    """Start the consent flow for the currently signed-in SISTER user."""
    config = _oauth_config(request)
    params = {
        "client_id": config.client_id,
        "redirect_uri": _redirect_uri(request, config),
        "response_type": "code",
        "scope": " ".join(config.scopes),
        "access_type": "offline",
        "prompt": "consent",
        "state": sign_state(_user_id(user), config.secret_key),
    }
    return RedirectResponse(f"{AUTH_URL}?{urlencode(params)}", status_code=302)


@router.get("/auth/google/drive/callback")
async def google_drive_callback(
    request: Request,
    db=Depends(_get_db),
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Exchange Google's callback and persist the grant for the identity in signed state."""
    config = _oauth_config(request)
    if error:
        logger.info("Google Drive consent was declined")
        return RedirectResponse("/settings/google-drive?google_drive=denied", status_code=303)
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing Google OAuth callback parameters")
    try:
        user_id = verify_state(state, config.secret_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid or expired Google OAuth state") from exc

    redirect_uri = _redirect_uri(request, config)
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            TOKEN_URL,
            data={
                "code": code,
                "client_id": config.client_id,
                "client_secret": config.client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if response.status_code != 200:
        logger.warning("Google Drive token exchange failed (status=%s)", response.status_code)
        raise HTTPException(status_code=502, detail="Google token exchange failed")

    token_data = response.json()
    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        # Google may omit a refresh token when an account reconnects an existing grant.
        existing = await get_token_async(db, UserGoogleDriveToken, user_id)
        if existing is not None:
            refresh_token = decrypt_token(existing.encrypted_refresh_token, config.secret_key)
    if not refresh_token:
        raise HTTPException(status_code=502, detail="Google did not provide a refresh token; retry consent")

    email = None
    if access_token:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                profile = await client.get(
                    "https://openidconnect.googleapis.com/v1/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if profile.status_code == 200:
                    email = profile.json().get("email")
        except httpx.RequestError as exc:
            logger.info("Google account email lookup failed (%s)", type(exc).__name__)

    await save_token_async(
        db,
        UserGoogleDriveToken,
        user_id,
        refresh_token,
        config,
        access_token=access_token,
        expires_in=token_data.get("expires_in"),
        email=email,
    )
    logger.info("Google Drive connected for a SISTER user")
    return RedirectResponse("/settings/google-drive?google_drive=connected", status_code=303)


@router.get("/auth/google/drive/status")
async def google_drive_status(
    request: Request,
    user=Depends(_current_user),
    db=Depends(_get_db),
):
    """Report the current user's Google Drive connection without exposing tokens."""
    token = await get_token_async(db, UserGoogleDriveToken, _user_id(user))
    return {
        "configured": all(_client_pair()) and bool(os.getenv("SISTER_GOOGLE_DRIVE_TOKEN_SECRET", "").strip()),
        "connected": token is not None,
        "email": token.email if token else None,
        "scopes": token.scopes.split() if token and token.scopes else [],
    }


@router.post("/settings/google-drive/disconnect")
async def disconnect_google_drive(
    request: Request,
    user=Depends(_current_user),
    db=Depends(_get_db),
):
    """Revoke the current user's Google grant and remove its local token record."""
    config = _oauth_config(request)
    token = await get_token_async(db, UserGoogleDriveToken, _user_id(user))
    if token is not None:
        refresh_token = decrypt_token(token.encrypted_refresh_token, config.secret_key)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(REVOKE_URL, data={"token": refresh_token})
        except httpx.RequestError as exc:
            logger.info("Google Drive revocation request failed (%s)", type(exc).__name__)
        await revoke_token_async(db, UserGoogleDriveToken, _user_id(user))
    return RedirectResponse("/settings/google-drive?google_drive=disconnected", status_code=303)


@router.get("/settings/google-drive", response_class=HTMLResponse)
async def google_drive_settings(
    request: Request,
    user=Depends(_current_user),
    db=Depends(_get_db),
):
    """Show connection status and connect/disconnect controls for this account."""
    from .web import _get_theme

    token = await get_token_async(db, UserGoogleDriveToken, _user_id(user))
    configured = all(_client_pair()) and bool(os.getenv("SISTER_GOOGLE_DRIVE_TOKEN_SECRET", "").strip())
    return _get_theme(request).render(
        "google_drive_settings.html",
        request,
        user=user,
        page_title="Google Drive",
        sidebar_enabled=False,
        configured=configured,
        connected=token is not None,
        google_email=token.email if token else None,
        notice=request.query_params.get("google_drive", ""),
    )


async def get_google_drive_credentials(request: Request, user_id: str):
    """Return refreshed credentials for ``user_id`` using SISTER's configured OAuth client."""
    config = _oauth_config(request)
    async with database._get_session_factory()() as db:
        token = await get_token_async(db, UserGoogleDriveToken, str(user_id))
        if token is None:
            return None
        credentials = build_credentials(token, config)
        return await refresh_if_needed_async(db, token, credentials, config)
