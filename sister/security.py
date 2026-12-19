"""Content-Security-Policy handling for the web UI (per-request script nonce).

``aecs4u-auth`` emits one static, permissive CSP (``'unsafe-inline'`` and ``'unsafe-eval'`` for scripts, many CDN
hosts).
For application pages this middleware generates a nonce per request, exposes it as ``request.state.csp_nonce`` (the
theme and SISTER's templates put it on their inline ``<script>`` tags) and rewrites the policy so that scripts need that
nonce. Interactive API docs (Swagger UI / ReDoc, third-party bundles loaded from CDNs) keep the package policy.
"""

from __future__ import annotations

import base64
import os
import re
import secrets
from urllib.parse import parse_qs

# Swagger UI / ReDoc are third-party bundles that need the relaxed policy.
_DOCS_PREFIXES = ("/docs", "/redoc", "/openapi.json")

# Everything the application pages need is served from 'self' (assets are vendored, see sister/static/vendor).
# style-src keeps 'unsafe-inline': templates use style="" attributes (low risk, unlike scripts).
_STRICT_DIRECTIVES = {
    "style-src": "'self' 'unsafe-inline'",
    "font-src": "'self' data:",
    "connect-src": "'self'",
    # UI imagery is either same-origin, embedded data, or explicitly widened on pages that need a map.
    # img.clerk.com: the profile picture of a Clerk sign-in, shown in the header of every page.
    "img-src": "'self' data: blob: https://img.clerk.com",
}


# Pages that load the Google Maps JavaScript API (Photorealistic 3D Maps) get these extra sources on top of the strict
# policy; no other page does. Paths are matched exactly.
_GOOGLE_3D_PATHS = ("/3d",)
_GOOGLE_3D_SOURCES = {
    "script-src": "https://maps.googleapis.com https://*.gstatic.com 'wasm-unsafe-eval'",
    "connect-src": "https://*.googleapis.com https://*.gstatic.com https://*.google.com data: blob:",
    "img-src": "https://*.google.com https://*.googleapis.com https://*.gstatic.com",
    "worker-src": "blob:",
}

# Cadastral pages use self-hosted Leaflet plus public tile services. Proj4JS
# remains on cdnjs for the planimetria viewer; all map APIs are same-origin.
_CADASTRAL_MAP_SOURCES = {
    "script-src": "https://cdnjs.cloudflare.com",
    "style-src": "'self' 'unsafe-inline'",
    "img-src": "https://*.tile.openstreetmap.org https://server.arcgisonline.com https://*.tile.opentopomap.org",
}


# Clerk SSO: aecs4u-theme's auth_base.html and aecs4u-auth's /auth/clerk/callback load clerk-js from jsDelivr and talk
# to the Clerk frontend API; only these two pages get those sources (no other page, no other script host).
_CLERK_AUTH_PATHS = ("/auth/login", "/auth/clerk/callback")
_CLERK_SOURCES = {
    # challenges.cloudflare.com and *.protect.clerk.com serve Clerk's bot protection (scripts, calls and a frame).
    "script-src": "https://cdn.jsdelivr.net https://challenges.cloudflare.com https://*.protect.clerk.com",
    "connect-src": "https://*.clerk.accounts.dev https://clerk-telemetry.com https://*.protect.clerk.com https://*.client.protect.clerk.com:*",
    "img-src": "https://img.clerk.com",
    "frame-src": "https://challenges.cloudflare.com",
}

_HOSTNAME_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", re.IGNORECASE)


def clerk_frontend_origin(publishable_key: str) -> str | None:
    """Return the Frontend API origin encoded in a Clerk publishable key (``pk_live_<base64 of "host$">``).

    Production instances use their own domain, which the ``*.clerk.accounts.dev`` wildcard does not cover. Anything that
    does not decode to a plain host name is rejected, so a malformed key cannot inject text into the policy.
    """
    parts = publishable_key.strip().split("_", 2)
    if len(parts) != 3 or parts[0] != "pk" or parts[1] not in ("test", "live"):
        return None
    try:
        decoded = base64.b64decode(parts[2] + "=" * (-len(parts[2]) % 4), validate=True).decode("ascii")
    except ValueError:  # binascii.Error and UnicodeDecodeError are both subclasses
        return None
    host = decoded.removesuffix("$")
    return f"https://{host}" if _HOSTNAME_RE.fullmatch(host) else None


def _clerk_sources() -> dict[str, str]:
    """The Clerk page sources, widened to the Frontend API of the configured instance."""
    key = os.getenv("CLERK_PUBLISHABLE_KEY") or os.getenv("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY") or ""
    origin = clerk_frontend_origin(key)
    if origin is None:
        return _CLERK_SOURCES
    widened = {name: f"{_CLERK_SOURCES[name]} {origin}" for name in ("script-src", "connect-src")}
    return {**_CLERK_SOURCES, **widened}


def _uses_cadastral_map(path: str, query_string: str) -> bool:
    """Return whether a rendered UI route can request cadastral base-map tiles."""
    if path == "/documents" and "cadastral-map" in parse_qs(query_string).get("view", []):
        return True
    parts = path.strip("/").split("/")
    if len(parts) == 2 and parts[0] in {"persons", "companies", "results"}:
        return True
    return parts[0] == "documents" and (
        (len(parts) == 2 and parts[1].isdigit()) or (len(parts) == 3 and parts[1].isdigit() and parts[2] == "plan")
    )


def strip_unsafe_eval(csp: str) -> str:
    """Remove ``'unsafe-eval'`` from every directive of a Content-Security-Policy value."""
    directives = []
    for directive in csp.split(";"):
        tokens = [token for token in directive.split() if token != "'unsafe-eval'"]
        if tokens:
            directives.append(" ".join(tokens))
    return "; ".join(directives)


def apply_nonce_policy(csp: str, nonce: str, extra_sources: dict[str, str] | None = None) -> str:
    """Rewrite *csp* so scripts need *nonce*: no ``'unsafe-inline'``/``'unsafe-eval'``, no third-party script hosts.

    *extra_sources* (directive -> sources) widens the named directives for one page, e.g. the Google 3D map.
    """
    replacements = {"script-src": f"'self' 'nonce-{nonce}' blob:", **_STRICT_DIRECTIVES}
    extra = dict(extra_sources or {})
    extra_frames = extra.pop("frame-src", "").split()  # appended below to the frames the package already allows
    for name, sources in extra.items():
        replacements[name] = f"{replacements[name]} {sources}" if name in replacements else sources
    directives = []
    seen = set()
    frame_src_seen = False
    for directive in csp.split(";"):
        tokens = directive.split()
        if not tokens:
            continue
        name = tokens[0].lower()
        if name in replacements:
            directives.append(f"{tokens[0]} {replacements[name]}")
            seen.add(name)
        elif name == "frame-src":
            # Preserve auth-provider frames from the package policy while
            # allowing the embedded Google Maps and Street View views.
            sources = [source for source in tokens[1:] if source != "'none'"]
            if "'self'" not in sources and not sources:
                sources.append("'self'")
            if "https://*.google.com" not in sources:
                sources.append("https://*.google.com")
            sources.extend(source for source in extra_frames if source not in sources)
            directives.append(f"{tokens[0]} {' '.join(sources)}")
            frame_src_seen = True
        else:
            directives.append(" ".join(tokens))
    for name, value in replacements.items():
        if name not in seen:
            directives.append(f"{name} {value}")
    if not frame_src_seen:
        directives.append(" ".join(["frame-src", "'self'", "https://*.google.com", *extra_frames]))
    return "; ".join(directives)


class CspNonceMiddleware:
    """ASGI middleware: per-request script nonce + nonce-based CSP for application pages."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(_DOCS_PREFIXES):
            return await self.app(scope, receive, send)

        nonce = secrets.token_urlsafe(16)
        query = scope.get("query_string", b"").decode("latin-1")
        document_path = scope["path"].rstrip("/")
        if scope["path"] in _GOOGLE_3D_PATHS:
            extra = _GOOGLE_3D_SOURCES
        elif document_path in _CLERK_AUTH_PATHS:
            extra = _clerk_sources()
        elif _uses_cadastral_map(scope["path"], query):
            extra = _CADASTRAL_MAP_SOURCES
        else:
            extra = None
        scope.setdefault("state", {})["csp_nonce"] = nonce

        async def send_with_policy(message):
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if name.lower() == b"content-security-policy":
                        value = apply_nonce_policy(value.decode("latin-1"), nonce, extra).encode("latin-1")
                    headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_policy)


# Backwards-compatible name used by earlier code/tests.
CspTighteningMiddleware = CspNonceMiddleware


class SecureCookieMiddleware:
    """Add the ``Secure`` attribute to the session cookie whenever the request arrived over HTTPS.

    ``Secure`` must not be set on plain-HTTP deployments (browsers would drop the cookie and nobody could sign in), so
    it follows the request: ``scope["scheme"] == "https"`` (uvicorn derives it from ``X-Forwarded-Proto`` when
    ``--proxy-headers`` is enabled and the proxy is trusted). Set ``force=True`` (env ``SISTER_COOKIE_SECURE=always``)
    to add it unconditionally, e.g. behind a TLS-terminating proxy that does not forward the protocol.
    """

    def __init__(self, app, cookie_names: tuple[str, ...], force: bool = False) -> None:
        self.app = app
        self.cookie_names = tuple(name.lower() for name in cookie_names)
        self.force = force

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not (self.force or scope.get("scheme") == "https"):
            return await self.app(scope, receive, send)

        async def send_secure(message):
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if name.lower() == b"set-cookie":
                        text = value.decode("latin-1")
                        cookie_name = text.split("=", 1)[0].strip().lower()
                        attrs = [part.strip().lower() for part in text.split(";")[1:]]
                        if cookie_name in self.cookie_names and "secure" not in attrs:
                            value = (text + "; Secure").encode("latin-1")
                    headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_secure)
