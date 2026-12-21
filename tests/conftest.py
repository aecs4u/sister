"""Test configuration — stubs heavy optional dependencies and provides shared fixtures."""

import importlib
import logging
import os
import sys
import types

import pytest

# Pytest always runs against the isolated test database profile, regardless of
# the developer's default or shell environment.
os.environ["ENVIRONMENT"] = "testing"

from .pg_isolation import fresh_db, pg_test_schema  # noqa: F401  (isolated PostgreSQL schema for DB tests)

# The web routes fail closed (see sister.web._require_auth). Tests that exercise them without a login opt into the
# documented dev switch explicitly instead of depending on whatever the developer's .env says; tests that check the
# enforcement itself (tests/test_web_auth.py) override it per test. Must be set before ``sister.main`` is imported.
os.environ.setdefault("REQUIRE_AUTHENTICATION", "false")
os.environ.setdefault("SISTER_PDF_BASEMAP", "off")  # no tile requests from the suite


@pytest.fixture(autouse=True)
def _isolated_outputs_dir(tmp_path_factory, monkeypatch):
    """``save_response`` writes a JSON copy of every response into ``database.OUTPUTS_DIR``. Tests must never fill the real
    ``outputs/`` folder: the admin "Importa output" button would import their made-up responses into the live database.
    """
    try:
        from sister import database
    except Exception:  # noqa: BLE001 (a test that stubs the package away has nothing to redirect)
        yield
        return
    monkeypatch.setattr(database, "OUTPUTS_DIR", str(tmp_path_factory.getbasetemp() / "outputs"))
    yield


# ---------------------------------------------------------------------------
# Stub heavy optional dependencies that may not be installed in CI
# ---------------------------------------------------------------------------


def _install_test_stubs() -> None:
    try:
        importlib.import_module("bs4")
    except ModuleNotFoundError:
        bs4_mod = types.ModuleType("bs4")

        class BeautifulSoup:
            def __init__(self, html: str, parser: str):
                self.html = html
                self.parser = parser

            def find_all(self, _tag):
                return []

        bs4_mod.BeautifulSoup = BeautifulSoup
        sys.modules["bs4"] = bs4_mod

    try:
        importlib.import_module("playwright.async_api")
    except ModuleNotFoundError:
        playwright_pkg = types.ModuleType("playwright")
        async_api_mod = types.ModuleType("playwright.async_api")

        class Page:
            pass

        async_api_mod.Page = Page
        sys.modules["playwright"] = playwright_pkg
        sys.modules["playwright.async_api"] = async_api_mod

    try:
        importlib.import_module("rich.logging")
    except ModuleNotFoundError:
        rich_pkg = types.ModuleType("rich")
        rich_logging_mod = types.ModuleType("rich.logging")

        class RichHandler(logging.Handler):
            def __init__(self, **kwargs):
                super().__init__()

            def emit(self, record):
                pass

        rich_logging_mod.RichHandler = RichHandler
        sys.modules.setdefault("rich", rich_pkg)
        sys.modules["rich.logging"] = rich_logging_mod

    try:
        importlib.import_module("aecs4u_auth.browser")
    except ModuleNotFoundError:
        auth_pkg = types.ModuleType("aecs4u_auth")
        browser_mod = types.ModuleType("aecs4u_auth.browser")

        class BrowserConfig:
            pass

        class PageLogger:
            def __init__(self, _name: str = "test"):
                pass

            @staticmethod
            def reset_session():
                return None

            async def log(self, _page, _label: str):
                return None

        class _Session:
            is_valid = True
            page = object()

        class BrowserManager:
            def __init__(self, _config):
                self.is_authenticated = True
                self.session = _Session()

            async def initialize(self):
                return None

            async def login(self, service: str):
                return None

            async def start_keepalive(self):
                return None

            async def stop_keepalive(self):
                return None

            async def ensure_authenticated(self):
                return None

            async def close(self):
                return None

            async def graceful_shutdown(self):
                return None

        browser_mod.BrowserConfig = BrowserConfig
        browser_mod.PageLogger = PageLogger
        browser_mod.BrowserManager = BrowserManager

        sys.modules["aecs4u_auth"] = auth_pkg
        sys.modules["aecs4u_auth.browser"] = browser_mod


_install_test_stubs()


# ---------------------------------------------------------------------------
# Async noop helpers for DB stub patching
# ---------------------------------------------------------------------------


async def _noop(*_args, **_kwargs):
    return None


async def _zero(*_args, **_kwargs):
    return 0


async def _empty_list(*_args, **_kwargs):
    return []


async def _db_stats(*_args, **_kwargs):
    return {"total_requests": 0, "total_responses": 0, "successful": 0, "failed": 0, "pending": 0}


async def _job_ok(*_args, **_kwargs):
    return True


async def _job_none(*_args, **_kwargs):
    return None


async def _job_list(*_args, **_kwargs):
    return []


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def main_module(monkeypatch):
    """Import main.py and patch all DB functions to noops."""
    module = importlib.import_module("sister.main")
    services_mod = importlib.import_module("sister.services")
    routes_mod = importlib.import_module("sister.routes")
    database_mod = importlib.import_module("sister.database")

    # Stub DB functions on the modules that actually import them
    monkeypatch.setattr(services_mod, "save_request", _noop, raising=False)
    monkeypatch.setattr(services_mod, "save_requests_batch", _noop, raising=False)
    monkeypatch.setattr(services_mod, "save_response", _noop, raising=False)
    monkeypatch.setattr(services_mod, "cleanup_old_responses", _zero, raising=False)
    monkeypatch.setattr(services_mod, "load_stored_response", _noop, raising=False)
    monkeypatch.setattr(services_mod, "find_cached_response", _noop, raising=False)
    monkeypatch.setattr(services_mod, "compute_cache_key", lambda *a, **kw: "test_key", raising=False)
    monkeypatch.setattr(database_mod, "is_db_writable", lambda: True)
    monkeypatch.setattr(services_mod, "create_request_job", _job_ok, raising=False)
    monkeypatch.setattr(services_mod, "claim_request_job", _job_ok, raising=False)
    monkeypatch.setattr(services_mod, "update_request_job", _job_ok, raising=False)
    monkeypatch.setattr(services_mod, "get_request_job", _job_none, raising=False)
    monkeypatch.setattr(services_mod, "list_request_jobs_for_recovery", _job_list, raising=False)
    monkeypatch.setattr(services_mod, "heartbeat_request_job", _job_ok, raising=False)
    monkeypatch.setattr(routes_mod, "find_responses", _empty_list, raising=False)
    monkeypatch.setattr(routes_mod, "count_responses", _db_stats, raising=False)

    # Also patch on main for any tests that check main_module.* directly
    monkeypatch.setattr(module, "save_request", _noop, raising=False)
    monkeypatch.setattr(module, "save_requests_batch", _noop, raising=False)
    monkeypatch.setattr(module, "save_response", _noop, raising=False)
    monkeypatch.setattr(module, "cleanup_old_responses", _zero, raising=False)
    monkeypatch.setattr(module, "find_responses", _empty_list, raising=False)
    monkeypatch.setattr(module, "count_responses", _db_stats, raising=False)
    monkeypatch.setattr(module, "load_stored_response", _noop, raising=False)

    return module
