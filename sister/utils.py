"""SISTER portal browser automation."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import re
import time
import unicodedata
import weakref
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from aecs4u_auth.browser import PageLogger as _BasePageLogger
from bs4 import BeautifulSoup

if TYPE_CHECKING:  # Playwright is a development/local-session dependency, not installed in the production image
    from playwright.async_api import Page

from .models import CaptchaRequired
from .query_forms import get_query_form
from .result_parsers import omonimo_details, parse_intestato_value, parse_soggetto_selezionato
from .search_outcome import search_refinement_error

log = logging.getLogger("sister.utils")


FAST_PAGE_LOG = os.getenv("SISTER_PAGE_LOG_FAST", "true").strip().lower() in ("1", "true", "yes", "si")
# after a click the new document has already committed, so waiting for its "load" is enough; "networkidle" adds 500 ms of silence
FAST_NAV = os.getenv("SISTER_FAST_NAV", "false").strip().lower() in ("1", "true", "yes", "si")


# seconds a click / fill / check may wait for its element before the row fails (Playwright's own default is 30)
ACTION_TIMEOUT_MS = int(float(os.getenv("SISTER_ACTION_TIMEOUT_SECONDS", "15")) * 1000)
CACHE_STATIC = os.getenv("SISTER_CACHE_STATIC", "false").strip().lower() in ("1", "true", "yes", "si")
_STATIC_URL = re.compile(
    r"^https://sister3\.agenziaentrate\.gov\.it/.*\.(?:css|js|png|jpe?g|gif|svg|ico|woff2?|ttf|eot)(?:\?.*)?$", re.I
)
_STATIC_CACHE: OrderedDict[str, tuple[int, dict, bytes]] = OrderedDict()
_STATIC_CACHE_LOCK = asyncio.Lock()
_STATIC_CACHE_BYTES = 0
_STATIC_CACHE_MAX_ENTRIES = 128
_STATIC_CACHE_MAX_BYTES = 16 * 1024 * 1024
_STATIC_CACHE_MAX_ASSET_BYTES = 3_000_000
_STATIC_ROUTED: "weakref.WeakSet[Page]" = weakref.WeakSet()
_HOP_HEADERS = {"content-encoding", "content-length", "transfer-encoding", "connection"}


async def _serve_static(route) -> None:
    """Answer a style sheet, script, image or font from memory after its first download.

    One search loads 7 pages and each of them fetched ~40 identical files (≈400 kB): the pages are not cached by the portal's
    headers. The files are the same for the whole session, so they are kept for the life of the service.
    """
    url = route.request.url
    global _STATIC_CACHE_BYTES
    async with _STATIC_CACHE_LOCK:
        hit = _STATIC_CACHE.pop(url, None)
        if hit is not None:
            _STATIC_CACHE[url] = hit
    if hit is not None:
        status, headers, body = hit
        await route.fulfill(status=status, headers=headers, body=body)
        return
    response = await route.fetch()
    body = await response.body()
    headers = {k: v for k, v in response.headers.items() if k.lower() not in _HOP_HEADERS}
    if response.status == 200 and len(body) <= _STATIC_CACHE_MAX_ASSET_BYTES:
        async with _STATIC_CACHE_LOCK:
            previous = _STATIC_CACHE.pop(url, None)
            if previous is not None:
                _STATIC_CACHE_BYTES -= len(previous[2])
            _STATIC_CACHE[url] = (response.status, headers, body)
            _STATIC_CACHE_BYTES += len(body)
            while len(_STATIC_CACHE) > _STATIC_CACHE_MAX_ENTRIES or _STATIC_CACHE_BYTES > _STATIC_CACHE_MAX_BYTES:
                _old_url, _old_entry = _STATIC_CACHE.popitem(last=False)
                _STATIC_CACHE_BYTES -= len(_old_entry[2])
    await route.fulfill(status=response.status, headers=headers, body=body)


async def _cache_static_assets(page: Page) -> None:
    """Install the in-memory cache of the portal's static files on this tab (once)."""
    if not CACHE_STATIC or page in _STATIC_ROUTED:
        return
    await page.route(_STATIC_URL, _serve_static)
    _STATIC_ROUTED.add(page)


async def dump_error_page(page: Page, request_id: str, error: str) -> None:
    """Keep the page a failed search was looking at (HTML only), so the cause can be read later: logs/errors/<id>.html."""
    try:
        if page is None or page.is_closed():
            return
        folder = os.path.join("logs", "errors")
        os.makedirs(folder, exist_ok=True)
        html = await asyncio.wait_for(page.content(), timeout=5)
        safe = re.sub(r"[^\w\-]", "_", request_id)
        with open(os.path.join(folder, f"{safe}.html"), "w", encoding="utf-8") as handle:
            handle.write(f"<!-- URL: {page.url} -->\n<!-- Error: {error[:300]!r} -->\n\n{html}")
    except Exception as exc:  # noqa: BLE001 (diagnostics must never turn a failed row into a second failure)
        log.debug("Pagina di errore non salvata: %s", exc)


async def _click_nav(page: Page, locator, timeout: int = 60000) -> None:
    """Click something that opens another page and return only when that page has loaded.

    ``click()`` returns once the click is dispatched and a load-state wait right after it returns at once on the page that is
    being left, so the next step read the OLD page (or started a second navigation on top of the first). Waiting for the
    navigation itself is the one reliable "next page is here". A click that does not navigate within ``timeout`` fails the row,
    as it should: the portal did not answer.
    """
    async with page.expect_navigation(wait_until="networkidle" if not FAST_NAV else "load", timeout=timeout):
        # the click itself waits for the navigation it starts, and that wait uses the click's own timeout (the page default,
        # 15 s since ACTION_TIMEOUT_MS): a company with hundreds of properties needs the portal longer than that
        await locator.click(timeout=timeout)


async def _settle(page: Page, timeout: int = 30000) -> None:
    """Wait for the page that a click or a submit has just opened."""
    await page.wait_for_load_state("load" if FAST_NAV else "networkidle", timeout=timeout)


class PageLogger(_BasePageLogger):
    """Extended PageLogger that saves screenshots and collects page visit metadata."""

    def __init__(self, flow_name: str, base_dir: str = "logs/pages") -> None:
        super().__init__(flow_name, base_dir)
        self.page_visits: list[dict] = []

    async def log(self, page: Page, step_name: str) -> None:
        if FAST_PAGE_LOG:
            # bulk runs: the page_visit rows (step, url, time) are kept, the HTML dump and the screenshot (~0.5-1 s each,
            # five per query) are not; SISTER_PAGE_LOG_FAST=false brings them back for debugging a flow
            self.step += 1
            await self._record(page, step_name, None)
            return
        await super().log(page, step_name)
        screenshot_url = None
        try:
            from .database import OUTPUTS_DIR

            if page and not page.is_closed():
                pages_dir = os.path.join(OUTPUTS_DIR, "pages", _BasePageLogger._session_id or "unknown")
                os.makedirs(pages_dir, exist_ok=True)
                safe_name = re.sub(r"[^\w\-]", "_", step_name)
                filename = f"{self.step:02d}_{self.flow_name}_{safe_name}.png"
                filepath = os.path.join(pages_dir, filename)
                await asyncio.wait_for(page.screenshot(path=filepath, full_page=True), timeout=5)
                screenshot_url = f"/outputs/pages/{_BasePageLogger._session_id or 'unknown'}/{filename}"
        except Exception as e:
            log.debug("Screenshot save failed: %s", e)

        await self._record(page, step_name, screenshot_url)

    async def _record(self, page: Page, step_name: str, screenshot_url: str | None) -> None:
        # Collect page metadata — only extract form elements on form_compilato steps
        try:
            if page and not page.is_closed():
                form_elements = []
                errors = []
                if "form_compilato" in step_name:
                    try:
                        visit = await asyncio.wait_for(
                            _collect_page_metadata(page, step_name, screenshot_url), timeout=5
                        )
                        form_elements = visit.get("form_elements", [])
                        errors = visit.get("errors", [])
                    except Exception:
                        pass
                self.page_visits.append(
                    {
                        "step": step_name,
                        "url": page.url,
                        "timestamp": datetime.now().isoformat(),
                        "screenshot_url": screenshot_url,
                        "form_elements": form_elements,
                        "errors": errors,
                    }
                )
        except Exception:
            pass


async def _collect_page_metadata(page: Page, step_name: str, screenshot_url: str | None = None) -> dict:
    """Extract form elements and metadata from the current page."""
    url = page.url
    form_elements = []

    try:
        # Extract all visible form inputs, selects, textareas
        elements = await page.evaluate(
            """() => {
            const els = [];
            const forms = document.querySelectorAll('form');
            for (const form of forms) {
                const formName = form.getAttribute('name') || form.getAttribute('id') || '';
                if (formName === 'formricerca') continue;  // skip search bar

                for (const el of form.elements) {
                    if (el.type === 'hidden') continue;
                    if (el.type === 'radio' && !el.checked) continue;
                    const tag = el.tagName.toLowerCase();
                    const entry = {
                        tag: tag,
                        type: el.type || '',
                        name: el.name || '',
                        label: '',
                        value: '',
                    };
                    // Get value
                    if (tag === 'select') {
                        const opt = el.options[el.selectedIndex];
                        entry.value = opt ? opt.text.trim() + ' (' + opt.value + ')' : '';
                    } else if (el.type === 'radio' || el.type === 'checkbox') {
                        entry.value = el.checked ? el.value + ' [checked]' : el.value;
                    } else if (el.type === 'submit') {
                        entry.value = el.value;
                    } else {
                        entry.value = el.value || '';
                    }
                    // Find associated label
                    const id = el.id || el.name;
                    if (id) {
                        const lbl = document.querySelector('label[for="' + id + '"]');
                        if (lbl) entry.label = lbl.textContent.trim();
                    }
                    if (!entry.label) {
                        const td = el.closest('td');
                        if (td && td.previousElementSibling) {
                            const prevLabel = td.previousElementSibling.querySelector('label');
                            if (prevLabel) entry.label = prevLabel.textContent.trim();
                        }
                    }
                    els.push(entry);
                }
            }
            return els;
        }"""
        )
        form_elements = elements or []
    except Exception as e:
        log.debug("Form element extraction failed: %s", e)

    # Check for error messages on page
    errors = []
    try:
        error_divs = page.locator(".errore_txt, .errore, .alert-danger, .error")
        count = await error_divs.count()
        for i in range(min(count, 5)):
            txt = (await error_divs.nth(i).inner_text()).strip()
            if txt:
                errors.append(txt)
    except Exception:
        pass

    return {
        "step": step_name,
        "url": url,
        "timestamp": datetime.now().isoformat(),
        "screenshot_url": screenshot_url,
        "form_elements": form_elements,
        "errors": errors,
    }


SISTER_SCELTA_SERVIZIO_URL = "https://sister3.agenziaentrate.gov.it/Visure/SceltaServizio.do?tipo=/T/TM/VCVC_"


ADE_AREA_PERSONALE_URL = "https://telematici.agenziaentrate.gov.it/Main/SceltaServizio.do"


async def _navigate_to_scelta_servizio(page: Page, page_logger: PageLogger, max_retries: int = 3) -> None:
    """Navigate to SceltaServizio.do, retrying if we land on login.jsp (session handoff delay).

    If the SISTER session isn't established (login.jsp), falls back to the ADE portal
    service selection flow to re-establish the SSO federation.
    """
    for attempt in range(1, max_retries + 1):
        await page.goto(SISTER_SCELTA_SERVIZIO_URL, timeout=60000)
        await page.wait_for_load_state("networkidle", timeout=30000)

        current_url = page.url
        if "SceltaServizio.do" in current_url:
            provincia_count = await page.locator("select[name='listacom'] option").count()
            if provincia_count > 1:
                await page_logger.log(page, "scelta_servizio")
                log.info("SceltaServizio raggiunta (%d province)", provincia_count - 1)
                return

        if "login.jsp" in current_url:
            log.warning(
                "Sessione SISTER non pronta (login.jsp), tentativo %d/%d — navigando via portale ADE...",
                attempt,
                max_retries,
            )
            await page_logger.log(page, f"login_jsp_tentativo_{attempt}")

            # Navigate through the ADE portal to establish SISTER SSO
            try:
                await page.goto(ADE_AREA_PERSONALE_URL, timeout=60000)
                await page.wait_for_load_state("networkidle", timeout=30000)
                await page_logger.log(page, f"ade_portal_{attempt}")

                # Search for SISTER and click "Vai al servizio"
                search_box = page.get_by_role("textbox", name="Cerca il servizio")
                if await search_box.count() > 0:
                    await search_box.click()
                    await search_box.fill("SISTER")
                    await search_box.press("Enter")
                    await page.wait_for_load_state("networkidle", timeout=15000)

                    vai_link = page.get_by_role("link", name="Vai al servizio").first
                    if await vai_link.count() > 0:
                        await vai_link.click()
                        await page.wait_for_load_state("networkidle", timeout=30000)
                        await page_logger.log(page, f"sister_via_ade_{attempt}")

                        # Check for session lock
                        content = await page.content()
                        if "Utente gia' in sessione" in content:
                            raise Exception("Utente già in sessione su un'altra postazione")

                        # Try navigating through Conferma -> Consultazioni -> Visure -> Conferma Lettura
                        for label, role, name in [
                            ("conferma", "button", "Conferma"),
                            ("consultazioni", "link", "Consultazioni e Certificazioni"),
                            ("visure_catastali", "link", "Visure catastali"),
                            ("conferma_lettura", "link", "Conferma Lettura"),
                        ]:
                            try:
                                locator = page.get_by_role(role, name=name)
                                if await locator.count() > 0:
                                    await locator.click(timeout=10000)
                                    await page.wait_for_load_state("networkidle", timeout=15000)
                                    log.debug("ADE navigation: %s", label)
                            except Exception:
                                log.debug("ADE navigation skip: %s", label)

                        # Verify we landed on SceltaServizio
                        if "SceltaServizio.do" in page.url:
                            provincia_count = await page.locator("select[name='listacom'] option").count()
                            if provincia_count > 1:
                                await page_logger.log(page, "scelta_servizio")
                                log.info("SceltaServizio raggiunta via ADE (%d province)", provincia_count - 1)
                                return

                        # If not, try one more direct navigation (SSO might be active now)
                        await page.goto(SISTER_SCELTA_SERVIZIO_URL, timeout=60000)
                        await page.wait_for_load_state("networkidle", timeout=30000)

                        if "SceltaServizio.do" in page.url:
                            provincia_count = await page.locator("select[name='listacom'] option").count()
                            if provincia_count > 1:
                                await page_logger.log(page, "scelta_servizio")
                                log.info(
                                    "SceltaServizio raggiunta dopo ADE redirect (%d province)", provincia_count - 1
                                )
                                return

            except Exception as e:
                if "Utente già in sessione" in str(e):
                    raise
                log.warning("Navigazione via ADE fallita: %s", e)

            if attempt < max_retries:
                await asyncio.sleep(3)
                continue

        await page_logger.log(page, f"scelta_servizio_fallita_{attempt}")
        raise Exception(f"Sessione scaduta o errore caricamento pagina - URL: {page.url}")


def _table_rows(scope) -> list[dict]:
    """Rows of one parsed SISTER result table (or page) as dicts keyed by column header."""
    headers = [th.get_text(strip=True) for th in scope.find_all("th")]
    rows = []
    for tr in scope.find_all("tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if cells:
            # Se ci sono meno celle che header, aggiungi celle vuote
            while len(cells) < len(headers):
                cells.append("")
            row = {key: value for key, value in zip(headers, cells) if key or value}
            for control in tr.find_all("input", attrs={"type": ["radio", "checkbox"]}):
                name, value = control.get("name") or control.get("property"), control.get("value")
                if name and value and name not in row:
                    row[name] = value
            rows.append(row)
    return rows


def parse_table(html):
    """Rows of a SISTER result table as dicts keyed by column header.

    The unnamed leading column holds the row's radio button: it is dropped when blank, and the radio's ``value``
    (which identifies the row on the portal, e.g. ``visImmSel`` with the catasto comune code) is kept under the
    radio's ``name``. Short rows are padded with empty cells.
    """
    return _table_rows(BeautifulSoup(html, "html.parser"))


async def _radio_values(page, selector: str) -> list[str]:
    """The ``value`` of every element matching ``selector``, in one browser call.

    A list can hold thousands of rows (one owner: 5,190 immobili); asking the browser for each radio in turn is one
    round trip per row and each has to find its row again, which took minutes. This is a single call.
    """
    return [str(value or "") for value in await page.eval_on_selector_all(selector, "els => els.map(e => e.value)")]


async def _comune_selector(page) -> str:
    """CSS selector of the comune dropdown: current SISTER forms use ``comuneCat``, older ones ``denomComune``."""
    if await page.locator("select[name='comuneCat']").count() > 0:
        return "select[name='comuneCat']"
    return "select[name='denomComune']"


_AMBIGUOUS_OPTION_DECISIONS: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar(
    "sister_ambiguous_option_decisions", default=None
)


@contextlib.contextmanager
def record_ambiguous_options():
    """Collect tie-break decisions made by the current extraction workflow."""
    decisions: list[dict] = []
    token = _AMBIGUOUS_OPTION_DECISIONS.set(decisions)
    try:
        yield decisions
    finally:
        _AMBIGUOUS_OPTION_DECISIONS.reset(token)


def _option_control_name(selector: str) -> str:
    match = re.search(r"\[\s*name\s*=\s*(['\"])(.*?)\1\s*\]", selector)
    return match.group(2) if match else selector


def _record_ambiguous_option(selector, requested, candidates, selected, resolution, confidence=None):
    """Record only visible labels and the resolution, never option values."""
    decisions = _AMBIGUOUS_OPTION_DECISIONS.get()
    if decisions is None:
        return

    labels = []
    selected_label = None
    for candidate in candidates:
        if isinstance(candidate, dict):
            value, label = candidate.get("value"), candidate.get("label", "")
        elif len(candidate) >= 3:
            _, value, label = candidate[:3]
        elif len(candidate) == 2:
            value, label = candidate
        else:
            continue
        label = str(label).strip()
        labels.append(label)
        if str(value) == str(selected):
            selected_label = label

    decision = {
        "control": _option_control_name(str(selector)),
        "requested": str(requested),
        "candidates": labels,
        "selected": selected_label if selected_label is not None else str(selected),
        "resolution": resolution,
    }
    if confidence is not None:
        decision["confidence"] = confidence
    decisions.append(decision)


def _fold_accents(text: str) -> str:
    """Upper case without accents: the portal writes CHATILLON where a source says Châtillon."""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper()


async def _rank_option_matches(page, selector, search_text):
    """Return a single best option or the equally ranked top candidates."""
    options = await page.locator(f"{selector} option").all()
    requested = str(search_text or "").strip()
    requested_upper = _fold_accents(requested)
    if not requested_upper:
        return None, []

    ranked = []
    province_code_match = None
    for option in options:
        value = await option.get_attribute("value")
        text = (await option.inner_text()).strip()
        if not value or not text:
            continue
        # The value is returned as the portal wrote it (NAZIONALE is " NAZIONALE-IT", with a leading space, and
        # select_option needs exactly that); only the comparisons use the trimmed form.
        value, text = str(value), str(text).strip()
        # A suppressed cadastral record must never be selected, even when its label is an exact match.
        if "soppress" in f"{value} {text}".lower():
            continue

        text_upper, value_upper = _fold_accents(text), _fold_accents(value.strip())
        if requested_upper == value_upper or requested_upper == text_upper:
            log.debug("Exact option match: '%s' -> '%s'", text, value)
            return value, []

        # Province options sometimes carry the two-letter code only in their value.
        if len(requested_upper) == 2 and value_upper.endswith(f" TERRITORIO-{requested_upper}"):
            province_code_match = province_code_match or (value, text)
            continue

        score = 0.0
        if text_upper.startswith(requested_upper):
            score = len(requested_upper) / max(1, len(text_upper))
        elif value_upper.startswith(requested_upper):
            score = len(requested_upper) / max(1, len(value_upper)) * 0.9
        elif requested_upper in text_upper:
            score = len(requested_upper) / max(1, len(text_upper)) * 0.6
        if score > 0:
            ranked.append((score, value, text))

    if province_code_match:
        value, text = province_code_match
        log.debug("Province code match: '%s' -> '%s'", text, value)
        return value, []
    if not ranked:
        log.warning("Nessun match trovato per '%s'", requested)
        return None, []

    best_score = max(item[0] for item in ranked)
    best = [item for item in ranked if abs(item[0] - best_score) < 1e-12]
    # Duplicate option values do not represent distinct choices.
    unique = []
    seen_values = set()
    for candidate in best:
        if candidate[1] not in seen_values:
            seen_values.add(candidate[1])
            unique.append(candidate)
    if len(unique) == 1:
        log.debug("Migliore match: '%s' (score: %.2f)", unique[0][1], best_score)
        return unique[0][1], []
    return None, unique


async def _resolve_option_ties(page, ties):
    """Resolve tied option groups through Jev when enabled, with a local fallback."""
    if not ties:
        return {}
    from . import jev

    choices = {}
    eligible = [tie for tie in ties if tie["selector"] in jev._SAFE_SELECTORS]
    if eligible and jev.jev_enabled():
        try:
            if len(eligible) == 1:
                tie = eligible[0]
                choice = await jev.choose_cadastral_option(
                    selector=tie["selector"],
                    requested=tie["requested"],
                    page_url=getattr(page, "url", ""),
                    candidates=[(item[1], item[2]) for item in tie["candidates"]],
                    page=page,
                )
                choices[tie["id"]] = choice
            else:
                batch = await jev.choose_cadastral_options(
                    page_url=getattr(page, "url", ""),
                    page=page,
                    decisions=[
                        {
                            "id": tie["id"],
                            "selector": tie["selector"],
                            "requested": tie["requested"],
                            "candidates": [(item[1], item[2]) for item in tie["candidates"]],
                        }
                        for tie in eligible
                    ],
                )
                # A batch is atomic: a partial map must not mix remote choices
                # with local fallbacks for other controls on the same page.
                if isinstance(batch, dict) and all(tie["id"] in batch for tie in eligible):
                    choices.update(batch)
        except Exception as exc:
            log.warning("Jev cadastral choice unavailable (%s); retaining local decision", type(exc).__name__)

    resolved = {}
    pending_records = []
    policy = jev.ambiguous_option_policy()
    for tie in ties:
        choice = choices.get(tie["id"])
        selected = getattr(choice, "option_value", None)
        confidence = getattr(choice, "confidence", None)
        if getattr(choice, "abstained", False):
            raise jev.JevAbstentionError(
                f"Jev could not confidently resolve {tie['requested']!r}; operator selection is required"
            )
        valid_values = {item[1] for item in tie["candidates"]}
        if selected in valid_values:
            pending_records.append((tie, selected, "jev", confidence))
            resolved[tie["id"]] = selected
        elif policy == "operator":
            raise jev.AmbiguousOptionError(
                f"Ambiguous cadastral option for {tie['requested']!r}; operator selection is required"
            )
        else:
            local_value = tie["candidates"][0][1]
            pending_records.append((tie, local_value, "local_tie_break", None))
            resolved[tie["id"]] = local_value
    for tie, selected, resolution, confidence in pending_records:
        _record_ambiguous_option(tie["selector"], tie["requested"], tie["candidates"], selected, resolution, confidence)
    return resolved


async def find_best_option_match(page, selector, search_text):
    """Find the best dropdown option and resolve a genuine ranking tie safely."""
    value, candidates = await _rank_option_matches(page, selector, search_text)
    if not candidates:
        return value
    tie = {"id": "option", "selector": selector, "requested": str(search_text), "candidates": candidates}
    return (await _resolve_option_ties(page, [tie]))["option"]


async def find_best_option_matches(page, decisions):
    """Match several controls on one page, batching only their ambiguous choices."""
    results = {}
    ties = []
    for decision in decisions:
        decision_id = decision["id"]
        selector = decision["selector"]
        requested = decision["requested"]
        value, candidates = await _rank_option_matches(page, selector, requested)
        if candidates:
            ties.append(
                {
                    "id": decision_id,
                    "selector": selector,
                    "requested": str(requested),
                    "candidates": candidates,
                }
            )
        else:
            results[decision_id] = value

    # Resolve all ties before returning so operator policy never exposes partial results.
    results.update(await _resolve_option_ties(page, ties))
    return results


_MAX_CAPTCHA_ATTEMPTS = 5


async def _wait_for_captcha(page, timeout: int = 120):
    """Detect and wait for the user to solve a CAPTCHA if present.

    Handles two types:
    1. SISTER-native CAPTCHA: img#imgCaptcha + input[name='inCaptchaChars']
       → waits for the user to fill the code and submit (page navigates away)
    2. Generic reCAPTCHA/hCaptcha iframes
       → waits for the element to disappear

    Returns True once a CAPTCHA was solved, False when there was none. Raises ``CaptchaRequired`` when no human
    solved it in time, so callers never go on as if the request had been submitted. A solved CAPTCHA only means the
    field is gone: whether the portal accepted the request is decided by ``_confirm_request_submitted``.
    """
    # SISTER-native CAPTCHA
    captcha_input = page.locator("input[name='inCaptchaChars']")
    if await captcha_input.count() > 0:
        # After a wrong code SISTER re-renders the form with a NEW captcha (often at another URL), so a page
        # change is not proof of success: loop until the captcha field is gone, up to a few attempts.
        for attempt in range(1, _MAX_CAPTCHA_ATTEMPTS + 1):
            log.warning(
                "CAPTCHA SISTER rilevato (tentativo %d/%d) — in attesa che l'utente inserisca il codice (timeout %ds)...",
                attempt,
                _MAX_CAPTCHA_ATTEMPTS,
                timeout,
            )
            try:
                # Make it ready to type: bring the tab to the front and put the cursor in the code field
                await page.bring_to_front()
                await captcha_input.first.scroll_into_view_if_needed(timeout=3000)
                await captcha_input.first.focus(timeout=3000)
            except Exception as e:
                log.debug("Impossibile selezionare il campo CAPTCHA: %s", e)
            try:
                field = await captcha_input.first.element_handle(timeout=3000)
                deadline = asyncio.get_running_loop().time() + timeout
                while True:
                    try:
                        # False (or an error: context destroyed) once the form was submitted / page replaced
                        if not await field.evaluate("el => el.isConnected"):
                            break
                    except Exception:
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError("captcha non inviato")
                    await asyncio.sleep(0.3)
            except Exception:
                # The field vanished before we could grab it only if the form was submitted: re-check before giving up
                if await captcha_input.count() > 0:
                    log.warning("Timeout attesa CAPTCHA SISTER — richiesta non inoltrata, serve un operatore")
                    raise CaptchaRequired(
                        f"CAPTCHA SISTER non completato entro {timeout}s (tentativo {attempt}/{_MAX_CAPTCHA_ATTEMPTS})"
                    )
            try:
                await page.wait_for_load_state("networkidle", timeout=30000)
            except Exception as e:
                log.debug("networkidle dopo CAPTCHA non raggiunto: %s", e)
            if await captcha_input.count() == 0:
                log.info("CAPTCHA SISTER risolto, pagina navigata a: %s", page.url)
                return True
            log.warning("CAPTCHA SISTER errato — SISTER ha proposto un nuovo codice")
        raise CaptchaRequired(f"CAPTCHA SISTER non completato dopo {_MAX_CAPTCHA_ATTEMPTS} tentativi")

    # Generic CAPTCHA (reCAPTCHA, hCaptcha, etc.)
    generic_selectors = [
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha']",
        ".g-recaptcha",
        ".h-captcha",
    ]
    for selector in generic_selectors:
        if await page.locator(selector).count() > 0:
            log.warning("CAPTCHA rilevato — in attesa che l'utente lo risolva (timeout %ds)...", timeout)
            try:
                await page.locator(selector).first.wait_for(state="hidden", timeout=timeout * 1000)
                log.info("CAPTCHA risolto, riprendendo...")
                await page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                log.warning("Timeout attesa CAPTCHA — richiesta non inoltrata, serve un operatore")
                raise CaptchaRequired(f"CAPTCHA non completato entro {timeout}s")
            return True
    return False


# What SISTER shows after "Inoltra" (checked against the saved pages in logs/pages: 381 accepted, 1 rejected):
#   accepted -> page "Attesa": ``Codice di Richiesta: C<request-id>`` + ``Richiesta inoltrata: Verificare i risultati ...``
#   The "Codice di Richiesta" is the same for every request of an account/year (it is not a request id): the id of a
#   request is the ``id_richiesta`` of its row in "Richieste", which the download step reads.
#   rejected -> the "Tipo di visura" form again, ``Digitare correttamente il codice di sicurezza``, CAPTCHA still there
_REQUEST_ACCEPTED = re.compile(r"Richiesta\s+inoltrata", re.IGNORECASE)
_PORTAL_CODE = re.compile(r"Codice\s+di\s+Richiesta\s*:?\s*([A-Z0-9]{6,})", re.IGNORECASE)
_REQUEST_REJECTED = re.compile(r"Digitare\s+correttamente\s+il\s+codice\s+di\s+sicurezza", re.IGNORECASE)


def classify_submit_page(text: str, has_captcha_input: bool) -> dict:
    """Did SISTER accept the document request? (pure: the text of the page after Inoltra)

    ``confirmed`` needs the portal's own acknowledgement ("Richiesta inoltrata"), never just the absence of the
    CAPTCHA field: an error page can lack the field too. ``reason`` is ``captcha_rejected`` (the form came back) or
    ``no_confirmation`` (some other page).
    """
    code = _PORTAL_CODE.search(text or "")
    if _REQUEST_ACCEPTED.search(text or "") and not has_captcha_input:
        return {"confirmed": True, "portal_code": code.group(1).upper() if code else "", "reason": ""}
    if has_captcha_input or _REQUEST_REJECTED.search(text or ""):
        return {"confirmed": False, "portal_code": "", "reason": "captcha_rejected"}
    return {"confirmed": False, "portal_code": "", "reason": "no_confirmation"}


async def _confirm_request_submitted(page, wait: float = 6.0) -> dict:
    """Read the page after a submit and decide with ``classify_submit_page`` (waits a little for the navigation)."""
    result = {"confirmed": False, "portal_code": "", "reason": "unreadable"}
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        try:
            text = await page.inner_text("body")
            has_captcha = await page.locator("input[name='inCaptchaChars']").count() > 0
            result = classify_submit_page(text, has_captcha)
        except Exception as e:  # page navigating / context destroyed: look again
            log.debug("Conferma richiesta: pagina non leggibile: %s", e)
        if result["confirmed"] or result["reason"] == "captcha_rejected":
            return result
        if asyncio.get_running_loop().time() >= deadline:
            return result
        await asyncio.sleep(0.5)


async def _select_sezione(page, comune: str, sezione=None):
    """Select the sezione dropdown only when explicitly requested.

    Only interacts with the sezione dropdown if a sezione value was provided.
    Does NOT click 'scegli la sezione' or modify the dropdown otherwise.

    Returns the selected sezione value, or None.
    """
    if not sezione:
        return None

    sezione_select = page.locator("select[name='sezione']")
    sezione_options = await sezione_select.locator("option").all()

    # If dropdown is empty, click "scegli la sezione" to load options
    if not sezione_options:
        try:
            sel_btn = page.locator("input[name='selSezione'][value='scegli la sezione']")
            if await sel_btn.count() > 0:
                await sel_btn.click()
                await page.wait_for_load_state("networkidle", timeout=30000)
                sezione_options = await sezione_select.locator("option").all()
        except Exception:
            pass

    if not sezione_options:
        log.warning("Sezione '%s' richiesta ma nessuna sezione disponibile per '%s'", sezione, comune)
        return None

    sezione_value = await find_best_option_match(page, "select[name='sezione']", sezione)
    if sezione_value:
        log.info("Sezione: [cyan]%s[/cyan]", sezione_value)
        await sezione_select.select_option(sezione_value)
        return sezione_value

    available = []
    for option in sezione_options:
        value = await option.get_attribute("value")
        text_content = await option.inner_text()
        if value and text_content:
            available.append(f"{text_content.strip()} ({value})")
    log.warning("Sezione '%s' non trovata. Disponibili: %s", sezione, ", ".join(available))
    return None


def _urban_section_fallback(selected, sezione, sezione_urbana):
    """The sezione urbana to type when the ``sezione`` given could not be selected.

    The prefix of a listed foglio (``RA/103``, ``PON/4``) is a census section in Ravenna (a ``sezione`` option exists) but
    an *urban* section in Genova, Napoli and others (no such option: the form has the separate ``sezUrb`` input). A list
    built from the radios cannot tell which, so when the comune has no matching ``sezione`` the code is typed as the
    sezione urbana. Without it the parcel is searched without its section and SISTER answers "nessuna corrispondenza",
    a final answer that is not true.
    """
    if sezione_urbana or selected or not sezione:
        return sezione_urbana
    code = str(sezione).strip()
    return code.upper() if re.fullmatch(r"[A-Za-z0-9]{1,3}", code) else None


IMMOBILI_RADIOS = "input[type='radio'][property='visImmSel'], input[type='radio'][name='visImmSel']"
_FALSE_VALUES = {"0", "false", "no", "n", "off", "f", "non"}


async def _classify_immobili_radios(page, radio_count: int) -> tuple[list[int], set[int], int]:
    """Split the immobili list into the rows to visit, the 'Bene comune non censibile' rows and the soppressi count."""
    values = await _radio_values(page, IMMOBILI_RADIOS)
    active: list[int] = []
    bene_comune: set[int] = set()
    soppressi = 0
    for i in range(min(radio_count, len(values))):
        val = values[i]
        if "Soppress" in val:
            soppressi += 1
            continue
        active.append(i)
        if "Bene comune" in val:
            bene_comune.add(i)
    return active, bene_comune, soppressi


async def _extract_intestati_with_identity(page) -> list[dict]:
    """The Intestati table, completed with what the owner radios carry (sesso, luogo e data di nascita, sede).

    The table gives name, codice fiscale, titolarita' and quota; the ``intestatoSelezionato`` radios of the same page
    give the sex and the birth data as separate fields. Rows and radios are paired by position, and only when
    their number matches and the codici fiscali agree.
    """
    rows = await _extract_intestati_playwright(page)
    values = await _radio_values(page, "input[type='radio'][name='intestatoSelezionato']")
    if not rows or len(values) != len(rows):
        return rows
    for i, row in enumerate(rows):
        identity = parse_intestato_value(values[i])
        row_id = (row.get("Codice fiscale") or "").strip().upper()
        if row_id and identity["codice_fiscale"] and row_id != identity["codice_fiscale"]:
            continue
        if not row_id and identity["codice_fiscale"]:
            row["Codice fiscale"] = identity["codice_fiscale"]
        for key in ("sesso", "luogo_nascita", "data_nascita", "sede"):
            if identity.get(key):
                row.setdefault(key, identity[key])
    return rows


async def _restore_immobili_list(
    page, page_logger, provincia, comune, sezione, foglio, particella, tipo_catasto, subalterno, sezione_urbana
):
    """Be on the immobili list again: step back from a sub-page, or re-submit the search when SISTER lost the list."""
    await _navigate_back_to_immobili_list(page)
    if await page.locator(IMMOBILI_RADIOS).count() == 0:
        await _resubmit_search_for_immobili_list(
            page,
            page_logger,
            provincia,
            comune,
            sezione,
            foglio,
            particella,
            tipo_catasto,
            subalterno,
            sezione_urbana,
        )
    await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)
    return page.locator(IMMOBILI_RADIOS)


INTESTATO_RADIOS = (
    "input[type='radio'][property='intestatoSelezionato'], input[type='radio'][name='intestatoSelezionato']"
)


def _flag(value) -> bool:
    return str(value if value is not None else "").strip().lower() not in _FALSE_VALUES | {""}


async def _owner_immobili_rows(page, label: str = "", nome: str = "") -> list[dict]:
    """The rows of an Immobili list opened from an owner (``visImmSel`` radios), tagged with their province."""
    rows = _extract_result_tables(await page.content()) or []
    values = await _radio_values(page, IMMOBILI_RADIOS)
    out = []
    for i, value in enumerate(values):
        row = dict(rows[i]) if i < len(rows) and isinstance(rows[i], dict) else {}
        if label:
            row["provincia"], row["provincia_nome"] = label, nome
        row["visImmSel"] = value
        out.append(row)
    return out


async def _back_to_intestati(page) -> None:
    """Press *Indietro* until the Intestati page (owner radios) is shown again; raise when it never is."""
    for _ in range(3):
        if await page.locator(INTESTATO_RADIOS).count() > 0:
            return
        back = page.locator("input[type='submit'][name='indietro']")
        if await back.count() == 0:
            break
        await _click_nav(page, back.first)
    if await page.locator(INTESTATO_RADIOS).count() == 0:
        raise RuntimeError(f"pagina Intestati non ritrovata dopo Indietro (pagina: {page.url})")


async def _read_owner_immobili(page, page_logger, tag: str, seen: set[str]) -> list[dict]:
    """On an Intestati page: for each owner select it, press *Immobili* and read the list of the owner's properties.

    Plain HTML, no CAPTCHA. The owner list is the one SISTER shows for the office set by the search (a province
    office gives that province's properties; the "Elenco Province" table is walked when the portal shows it).
    An owner already read in this run (same codice fiscale) is skipped. Ends on the Intestati page again.
    """
    owners = await _extract_owners(page)
    radios = page.locator(INTESTATO_RADIOS)
    total = await radios.count()
    out: list[dict] = []
    for i in range(total):
        owner = owners[i] if i < len(owners) else {}
        code = (owner.get("codice_fiscale") or "").strip().upper()
        if code and code in seen:
            continue
        entry = {"intestato": owner, "province": [], "immobili": []}
        out.append(entry)
        try:
            await page.locator(INTESTATO_RADIOS).nth(i).check()
            button = page.locator("input[name='immobili'][value='Immobili']")
            if await button.count() == 0:
                entry["error"] = "pulsante Immobili assente"
                continue
            await _click_nav(page, button.first)
            if await page.locator("input[name='inCaptchaChars']").count() > 0:
                entry["error"] = "CAPTCHA richiesto"
                await _back_to_intestati(page)
                continue
            if await page.locator(_PROVINCE_RADIOS).count() > 0:
                entry["province"] = _province_elenco(_extract_result_tables(await page.content()))
                n_prov = await page.locator(_PROVINCE_RADIOS).count()
                for j in range(n_prov):
                    if await page.locator(_PROVINCE_RADIOS).count() == 0:
                        back = page.locator("input[type='submit'][name='indietro']")
                        if await back.count() == 0:
                            break
                        await _click_nav(page, back.first)
                    pick = page.locator(_PROVINCE_RADIOS).nth(j)
                    label, _, nome = (await pick.get_attribute("value") or "").partition("#")
                    await pick.check()
                    await _click_nav(page, page.locator("input[name='immobili'][value='Immobili']").first)
                    await page_logger.log(page, f"immobili_intestatario_{tag}_{i + 1}_{j + 1}")
                    entry["immobili"].extend(await _owner_immobili_rows(page, label, nome.strip()))
                    back = page.locator("input[type='submit'][name='indietro']")
                    if await back.count() > 0:
                        await _click_nav(page, back.first)
            else:
                await page_logger.log(page, f"immobili_intestatario_{tag}_{i + 1}")
                entry["immobili"] = await _owner_immobili_rows(page)
            if code:
                seen.add(code)
            log.info(
                "[green]%d immobili[/green] dell'intestatario %s (%d/%d)",
                len(entry["immobili"]),
                code or owner.get("nome") or "?",
                i + 1,
                total,
            )
        except Exception as e:
            entry["error"] = str(e)[:200]
            log.warning("Immobili dell'intestatario %d/%d non letti: %s", i + 1, total, e)
        await _back_to_intestati(page)
    return out


async def _read_immobili_intestati(page, page_logger, immobili: list[dict], search: tuple):
    """Phase 1 of ``run_visura``: one pass over the immobili list, reading the Intestati page of each immobile.

    Every page involved is plain HTML without CAPTCHA, and "Indietro" from the Intestati page leaves the list valid
    (only a submitted request makes SISTER forget it), so the whole list is read before anything is requested. A
    CAPTCHA in phase 2 can then no longer cost us the owners of the immobili after the one it stopped at.

    Returns (all intestati, one result per immobile visited, soppressi skipped, bene comune indices).
    """
    log.info("Fase 1 (HTML): intestati di ogni immobile...")
    all_intestati: list[dict] = []
    results_list: list[dict] = []
    sezione_urbana = search[7]
    expand_owners = _flag(current_form_fields().get("immobili_intestatari"))
    owners_seen: set[str] = set()

    # Re-fill richiedente/motivo/sezUrb on results page (SISTER clears them after submit)
    await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)

    radio_count = await page.locator(IMMOBILI_RADIOS).count()
    active_indices, bene_comune_indices, skipped_soppresso = await _classify_immobili_radios(page, radio_count)
    if skipped_soppresso:
        log.info("Saltati %d immobili soppressi su %d totali", skipped_soppresso, radio_count)
    if bene_comune_indices:
        log.info("Trovati %d 'Bene comune non censibile' — intestati saltati per questi", len(bene_comune_indices))
    total_active = len(active_indices)
    log.info("Iterando per %d immobili attivi", total_active)

    for item_num, radio_idx in enumerate(active_indices, 1):
        imm_data = immobili[radio_idx] if radio_idx < len(immobili) else {}
        step_result = {"result_index": radio_idx + 1, "immobile": imm_data, "intestati": [], "visura": None}
        results_list.append(step_result)  # kept even if this immobile fails: the others are still read
        if radio_idx in bene_comune_indices:
            continue
        try:
            await page.locator(IMMOBILI_RADIOS).nth(radio_idx).click()
            log.info(
                "[%d/%d] Immobile radio %d — Sub.%s %s",
                item_num,
                total_active,
                radio_idx + 1,
                imm_data.get("Sub", "?"),
                imm_data.get("Indirizzo", "")[:30],
            )
            intestati_btn = page.locator("input[name='intestati'][value='Intestati']")
            if await intestati_btn.count() == 0:
                continue
            await intestati_btn.click()
            await page.wait_for_load_state("networkidle", timeout=30000)
            await page_logger.log(page, f"intestati_{radio_idx + 1}")
            step_intestati = await _extract_intestati_with_identity(page)
            log.info("[green]%d intestati[/green] per immobile (radio %d)", len(step_intestati), radio_idx + 1)
            all_intestati.extend(step_intestati)
            step_result["intestati"] = step_intestati
            if expand_owners and step_intestati:
                step_result["immobili_intestatari"] = await _read_owner_immobili(
                    page, page_logger, str(radio_idx + 1), owners_seen
                )
            await _navigate_back_to_immobili_list(page)
            await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)
        except Exception as e:
            step_result["error"] = str(e)[:200]
            log.warning("Intestati non letti per immobile %d/%d: %s", item_num, total_active, e)
            await _restore_immobili_list(page, page_logger, *search)

    if not results_list and immobili:
        results_list = [{"result_index": 1, "immobile": immobili[0], "intestati": all_intestati}]
    return all_intestati, results_list, skipped_soppresso, bene_comune_indices


def _owner_identifier(row: dict) -> str:
    return (row.get("Codice fiscale") or row.get("Codice Fiscale") or "").strip().upper()


def _plan_soggetto_requests(results_list: list[dict], bene_comune_indices: set[int]) -> dict[int, int | None]:
    """Which owner (row of the Intestati table) gets a Visura per Soggetto for each immobile.

    One owner per immobile, as before, but never an owner already requested for an earlier immobile of the same run:
    the document is the same, and every request costs a CAPTCHA. ``None`` = nothing to request for that immobile.
    """
    requested: set[str] = set()
    plan: dict[int, int | None] = {}
    for step in results_list:
        index = step["result_index"]
        owners = step.get("intestati") or []
        if (index - 1) in bene_comune_indices or not owners:
            plan[index] = None
            continue
        pick = next((i for i, row in enumerate(owners) if _owner_identifier(row) not in requested), None)
        if pick is None:
            plan[index] = None
            step.setdefault("documents", {})["soggetto"] = "duplicate"
            continue
        if _owner_identifier(owners[pick]):
            requested.add(_owner_identifier(owners[pick]))
        plan[index] = pick
    return plan


def _record_submit(step: dict, docs: dict, kind: str, confirmation: dict) -> None:
    """Store the outcome of one document request: ``requested`` only when the portal acknowledged it."""
    if confirmation.get("confirmed"):
        docs[kind] = "requested"
        if confirmation.get("portal_code"):
            step.setdefault("portal_codes", {})[kind] = confirmation["portal_code"]
        return
    docs[kind] = "unconfirmed"
    step.setdefault("submit_problems", {})[kind] = confirmation.get("reason") or "no_confirmation"
    log.warning("Richiesta %s non confermata dal portale (%s)", kind, step["submit_problems"][kind])


def _unconfirmed_documents(results_list: list[dict]) -> list[dict]:
    """The requests that were submitted but never acknowledged by the portal (to be re-checked in Richieste)."""
    return [
        {
            "result_index": step["result_index"],
            "kind": kind,
            "reason": (step.get("submit_problems") or {}).get(kind, ""),
        }
        for step in results_list
        for kind, state in (step.get("documents") or {}).items()
        if state == "unconfirmed"
    ]


def _pending_documents(results_list: list[dict]) -> list[dict]:
    """The document requests that did not go out (a CAPTCHA stopped the run): what a human has to finish."""
    pending = []
    for step in results_list:
        for kind, state in (step.get("documents") or {}).items():
            if state == "pending":
                pending.append({"result_index": step["result_index"], "kind": kind})
    return pending


async def _submit_visura_soggetto(page, page_logger, radio_idx: int, step_result: dict) -> bool:
    """From the Intestati page, press "Visura per Soggetto" and walk to the form that is submitted (CAPTCHA).

    Returns True when the request was submitted. May pass through RicercaPF / SceltaOmonimi first.
    """
    visura_sogg_btn = page.locator("input[name='visura'][value='Visura per Soggetto']")
    await visura_sogg_btn.click()
    await page.wait_for_load_state("networkidle", timeout=30000)

    submitted = False
    for _nav in range(5):
        current_url = page.url

        # TipoVisura.do — the visura options form. After picking an owner SISTER keeps the URL at
        # SceltaIntestatiIMM.do while already showing this form (with its own CAPTCHA), so detect it
        # from the page content as well as from the URL.
        if "TipoVisura" in current_url or await page.locator("form[name='TipoVisuraForm']").count() > 0:
            await _set_visura_form_defaults(page)
            await page_logger.log(page, f"visura_soggetto_{radio_idx + 1}")
            step_result["visura_soggetto"] = await _extract_visura_immobile_playwright(page)

            has_captcha = await _wait_for_captcha(page)
            if not has_captcha:
                inoltra_btn = page.locator(
                    "input[name='inoltra'][value='Inoltra'], input[type='submit'][value='Inoltra']"
                )
                if await inoltra_btn.count() > 0:
                    await inoltra_btn.click()
                    await page.wait_for_load_state("networkidle", timeout=30000)
            confirmation = await _confirm_request_submitted(page)
            step_result["_soggetto_confirmation"] = confirmation
            submitted = confirmation["confirmed"]
            break

        # RicercaPF.do — persona fisica search: click Ricerca to proceed
        if "RicercaPF" in current_url:
            log.info("Pagina RicercaPF — procedendo con ricerca")
            await page_logger.log(page, f"ricerca_pf_{radio_idx + 1}")
            ricerca_btn = page.locator("input[type='submit'][value='Ricerca'], input[name='ricerca'][value='Ricerca']")
            if await ricerca_btn.count() > 0:
                await ricerca_btn.first.click()
                await page.wait_for_load_state("networkidle", timeout=30000)
                continue

        # SceltaOmonimiPF.do — homonym selection: select first and proceed
        if "SceltaOmonimi" in current_url:
            log.info("Pagina SceltaOmonimi — selezionando primo soggetto")
            await page_logger.log(page, f"scelta_omonimi_{radio_idx + 1}")
            first_radio = page.locator("input[type='radio']").first
            if await first_radio.count() > 0:
                await first_radio.click()
            submit_btn = page.locator(
                "input[type='submit'][value='Conferma'], input[type='submit'][value='Prosegui'], input[type='submit']"
            ).first
            if await submit_btn.count() > 0:
                await submit_btn.click()
                await page.wait_for_load_state("networkidle", timeout=30000)
                continue

        # InoltraRichiestaVis.do — already submitted: confirm from the page, not from the URL
        if "InoltraRichiesta" in current_url:
            confirmation = await _confirm_request_submitted(page)
            step_result["_soggetto_confirmation"] = confirmation
            submitted = confirmation["confirmed"]
            break

        # Unknown page — log and break
        log.warning("Pagina inattesa durante Visura per Soggetto: %s", current_url)
        await page_logger.log(page, f"visura_soggetto_unexpected_{radio_idx + 1}")
        break

    if submitted:
        await page_logger.log(page, f"visura_soggetto_inoltrata_{radio_idx + 1}")
        log.info("Visura per Soggetto inoltrata per radio %d", radio_idx + 1)
    return submitted


async def _request_visura_documents(
    page, page_logger, results_list, bene_comune_indices, tipo_visura, visura_soggetto, search
) -> None:
    """Phase 2 of ``run_visura``: submit the document requests, one Visura per Immobile + one per Soggetto.

    Each request ends at the Tipo di visura form, which is where SISTER shows the CAPTCHA (a human types it; if nobody
    does, ``CaptchaRequired`` stops the run and the steps still marked ``pending`` are what is left to request).
    """
    plan = _plan_soggetto_requests(results_list, bene_comune_indices) if visura_soggetto else {}
    for step in results_list:
        docs = step.setdefault("documents", {})
        docs.setdefault("immobile", "pending")
        if visura_soggetto and plan.get(step["result_index"]) is not None:
            docs.setdefault("soggetto", "pending")

    for step in results_list:
        radio_idx = step["result_index"] - 1
        docs = step["documents"]

        # --- Visura Per Immobile ---
        radios = await _restore_immobili_list(page, page_logger, *search)
        await radios.nth(radio_idx).click()
        visura_btn = page.locator("input[name='visuraImm'][value='Visura Per Immobile']")
        if await visura_btn.count() > 0:
            await visura_btn.click()
            await page.wait_for_load_state("networkidle", timeout=30000)

            # Set default options: requested tipo visura, XML, differita
            await _set_visura_form_defaults(page, tipo_visura)
            await page_logger.log(page, f"visura_immobile_{radio_idx + 1}")

            # Extract visura data from the form page before submitting
            step["visura"] = await _extract_visura_immobile_playwright(page)

            # Wait for user to solve CAPTCHA (fills inCaptchaChars → form auto-submits)
            if not await _wait_for_captcha(page):
                # No CAPTCHA — click Inoltra manually
                inoltra_btn = page.locator(
                    "input[name='inoltra'][value='Inoltra'], input[type='submit'][value='Inoltra']"
                )
                if await inoltra_btn.count() > 0:
                    await inoltra_btn.click()
                    await page.wait_for_load_state("networkidle", timeout=30000)
            confirmation = await _confirm_request_submitted(page)
            await page_logger.log(page, f"visura_inoltrata_{radio_idx + 1}")
            _record_submit(step, docs, "immobile", confirmation)
            log.info(
                "Visura Per Immobile radio %d: %s%s",
                radio_idx + 1,
                docs["immobile"],
                f" (codice {confirmation['portal_code']})" if confirmation["portal_code"] else "",
            )

            # SISTER loses the session state after Inoltra
            await _resubmit_search_for_immobili_list(page, page_logger, *search)
        else:
            docs["immobile"] = "unavailable"

        # --- Visura per Soggetto (one owner, none already requested in this run) ---
        pick = plan.get(step["result_index"])
        if pick is None:
            continue
        radios = await _restore_immobili_list(page, page_logger, *search)
        await radios.nth(radio_idx).click()
        intestati_btn = page.locator("input[name='intestati'][value='Intestati']")
        if await intestati_btn.count() == 0:
            docs["soggetto"] = "unavailable"
            continue
        await intestati_btn.click()
        await page.wait_for_load_state("networkidle", timeout=30000)
        if await page.locator("input[name='visura'][value='Visura per Soggetto']").count() == 0:
            docs["soggetto"] = "unavailable"
            continue
        # With several intestati the portal lists one unchecked radio per owner and rejects the submit
        # ("Selezionare un Omonimo") until one is chosen.
        owner_radios = page.locator("input[type='radio'][name='intestatoSelezionato']")
        owners = await owner_radios.count()
        if owners:
            await owner_radios.nth(min(pick, owners - 1)).check()
            if owners > 1:
                log.info("Piu' intestati (%d) — Visura per Soggetto per l'intestato %d", owners, pick + 1)
        if await _submit_visura_soggetto(page, page_logger, radio_idx, step):
            _record_submit(step, docs, "soggetto", step.pop("_soggetto_confirmation", {"confirmed": True}))
        elif "_soggetto_confirmation" in step:
            _record_submit(step, docs, "soggetto", step.pop("_soggetto_confirmation"))
        await _resubmit_search_for_immobili_list(page, page_logger, *search)


async def run_visura(
    page,
    provincia="Trieste",
    comune="Trieste",
    sezione=None,
    foglio="9",
    particella="166",
    tipo_catasto="T",
    extract_intestati=True,
    subalterno=None,
    sezione_urbana=None,
    tipo_visura="completa",
    visura_soggetto=True,
    request_documents=None,
):
    """Search a property and request its visura (and, optionally, each owner's Visura per Soggetto).

    Two phases: first every HTML page is read (the immobili list and the Intestati page of each immobile: no
    CAPTCHA), then the document requests are submitted (Tipo di visura form: CAPTCHA).

    tipo_visura: 'completa', 'storica_analitica' or 'storica_sintetica' (Tipo visura on the request form).
    visura_soggetto: also request the Visura per Soggetto for the owners found (one owner per immobile, and never
        the same owner twice in one run; extra captcha per request).
    request_documents: False stops after phase 1 (HTML only, no CAPTCHA, nothing is requested or downloaded).
        Default: the ``richiedi_documenti`` form field, else True.
    """
    if request_documents is None:
        request_documents = (
            str(current_form_fields().get("richiedi_documenti", "true")).strip().lower() not in _FALSE_VALUES
        )
    # what _resubmit_search_for_immobili_list needs to bring the list back
    search = (provincia, comune, sezione, foglio, particella, tipo_catasto, subalterno, sezione_urbana)
    time0 = time.time()
    page_logger = PageLogger("visura")
    sezione_info = f", sezione={sezione}" if sezione else ""
    subalterno_info = f", sub={subalterno}" if subalterno else ""
    log.info(
        "[bold]Visura[/bold] %s/%s F.%s P.%s%s%s tipo=%s",
        provincia,
        comune,
        foglio,
        particella,
        sezione_info,
        subalterno_info,
        tipo_catasto,
    )

    # STEP 1: Selezione Ufficio Provinciale
    await _navigate_to_scelta_servizio(page, page_logger)

    # Trova e seleziona la provincia corretta
    provincia_options = await page.locator("select[name='listacom'] option").all()
    available_provinces = []
    for option in provincia_options:
        value = await option.get_attribute("value")
        text = await option.inner_text()
        if value and text:
            available_provinces.append(f"{text} ({value})")

    if len(available_provinces) == 0:
        raise Exception("Nessuna provincia disponibile - sessione scaduta")

    log.debug("Province disponibili: %d", len(available_provinces))

    provincia_value = await find_best_option_match(page, "select[name='listacom']", provincia)

    if not provincia_value:
        raise Exception(f"Provincia '{provincia}' non trovata. Disponibili: {', '.join(available_provinces[:10])}")

    log.info("Provincia: [cyan]%s[/cyan]", provincia_value)
    try:
        await page.locator("select[name='listacom']").select_option(provincia_value)
    except Exception as e:
        raise Exception(f"Errore selezione provincia '{provincia_value}': {e}")

    await _click_nav(page, page.locator("input[type='submit'][value='Applica']"), 30000)
    await page_logger.log(page, "provincia_applicata")

    # STEP 2: Ricerca per immobili
    log.info("Ricerca per immobile...")
    await page.get_by_role("link", name="Immobile").click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "immobile")

    # STEP 2.1: Seleziona tipo catasto (T=Terreni, F=Fabbricati)
    tipo_label = "Terreni" if tipo_catasto == "T" else "Fabbricati"
    log.info("Tipo catasto: [cyan]%s[/cyan] (%s)", tipo_catasto, tipo_label)
    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception as e:
        log.warning("Errore selezione tipo catasto: %s", e)

    # Trova e seleziona il comune corretto
    comune_options = await page.locator(f"{await _comune_selector(page)} option").all()
    available_comuni = []
    for option in comune_options:
        value = await option.get_attribute("value")
        text = await option.inner_text()
        if value and text:
            available_comuni.append(f"{text} ({value})")

    log.debug("Comuni disponibili: %d", len(available_comuni))

    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)

    if not comune_value:
        raise Exception(
            f"Comune '{comune}' non trovato per provincia '{provincia}'. Disponibili: {', '.join(available_comuni[:10])}"
        )

    log.info("Comune: [cyan]%s[/cyan]", comune_value)
    try:
        await page.locator(await _comune_selector(page)).select_option(comune_value)
    except Exception as e:
        raise Exception(f"Errore selezione comune '{comune_value}': {e}")

    selected = await _select_sezione(page, comune, sezione)
    sezione_urbana = _urban_section_fallback(selected, sezione, sezione_urbana)

    # Fill "Sezione urbana" — as given, or the sezione the comune has no such option for (see _urban_section_fallback)
    if sezione_urbana:
        sez_urb_field = page.locator("input[name='sezUrb']")
        if await sez_urb_field.count() > 0:
            await sez_urb_field.fill(str(sezione_urbana).upper())
            log.info("Sezione urbana: [cyan]%s[/cyan]", sezione_urbana)

    # Inserisci foglio, particella, subalterno
    log.info(
        "Foglio: [cyan]%s[/cyan]  Particella: [cyan]%s[/cyan]%s",
        foglio,
        particella,
        f"  Sub: [cyan]{subalterno}[/cyan]" if subalterno else "",
    )
    await page.locator("input[name='foglio']").click()
    await page.locator("input[name='foglio']").fill(str(foglio))
    await page.locator("input[name='particella1']").click()
    await page.locator("input[name='particella1']").fill(str(particella))
    if subalterno:
        await page.locator("input[name='subalterno1']").fill(str(subalterno))

    await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)
    await page_logger.log(page, "form_compilato")

    # Clicca Ricerca
    log.info("Esecuzione ricerca...")
    await page.locator("input[name='scelta'][value='Ricerca']").click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await _wait_for_captcha(page)
    await page_logger.log(page, "ricerca")

    # STEP 3: Gestisci conferma assenza subalterno (se necessario)
    try:
        conferma_button = page.locator("input[name='confAssSub'][value='Conferma']")
        if await conferma_button.count() > 0:
            log.warning("Confermi Assenza Subalterno — confermando automaticamente")
            await conferma_button.click()
            await page.wait_for_load_state("networkidle", timeout=30000)
            await page_logger.log(page, "conferma_subalterno")
    except Exception as e:
        log.debug("Conferma subalterno non necessaria: %s", e)

    # STEP 3.1: Controlla se la ricerca ha restituito risultati
    page_text = await page.inner_text("body")
    if "NESSUNA CORRISPONDENZA TROVATA" in page_text:
        elapsed = time.time() - time0
        log.warning("Nessuna corrispondenza trovata (%.1fs)", elapsed)
        return {
            "immobili": [],
            "results": [],
            "total_results": 0,
            "intestati": [],
            "error": "NESSUNA CORRISPONDENZA TROVATA",
            "page_visits": page_logger.page_visits,
        }

    # STEP 3.2: still on the search form? Then there is no result. The form's own table (it has a "Foglio" label) would be
    # read as the immobili list and the request reported as a success with no owners.
    await _raise_if_still_on_search_form(page)

    # STEP 4: Estrazione tabella Elenco Immobili
    log.info("Estraendo immobili...")
    try:
        immobili = []
        selectors = [
            "table.listaIsp4",
            "table[class*='lista']",
            "table:has(th:text('Foglio'))",
            "table",
        ]

        for selector in selectors:
            try:
                immobili_table = page.locator(selector)
                count = await immobili_table.count()
                log.debug("Selettore '%s': %d tabelle", selector, count)

                if count > 0:
                    for i in range(count):
                        try:
                            table_elem = immobili_table.nth(i)
                            immobili_html = await table_elem.inner_html(timeout=10000)
                            if "Foglio" in immobili_html or "Particella" in immobili_html:
                                immobili = parse_table(immobili_html)
                                log.info("[green]%d immobili[/green] estratti (%s)", len(immobili), selector)
                                break
                        except Exception as e:
                            log.debug("Errore tabella %d: %s", i, e)
                            continue

                    if immobili:
                        break

            except Exception as e:
                log.debug("Errore selettore '%s': %s", selector, e)
                continue

        if not immobili:
            log.warning("Tabella immobili non trovata")
            await page_logger.log(page, "immobili_non_trovati")
            immobili = []
    except Exception as e:
        log.error("Errore estrazione immobili: %s", e)
        immobili = []

    # Check if we're on the AssenzaSubalterno page with radio buttons
    radio_buttons_check = page.locator(
        "input[type='radio'][property='visImmSel'], input[type='radio'][name='visImmSel']"
    )
    has_radio_list = await radio_buttons_check.count() > 0

    # Se non servono intestati E non siamo sulla pagina con lista immobili
    if not extract_intestati and not has_radio_list:
        elapsed = time.time() - time0
        log.info("[green]Visura completata[/green] in %.1fs — %d immobili", elapsed, len(immobili))
        return {
            "immobili": immobili,
            "results": [],
            "total_results": len(immobili),
            "intestati": [],
            "page_visits": page_logger.page_visits,
        }

    # STEP 5 — phase 1, HTML sweep (see _read_immobili_intestati)
    all_intestati, results_list, skipped_soppresso, bene_comune_indices = await _read_immobili_intestati(
        page, page_logger, immobili, search
    )
    needs_human = None

    # STEP 6 — phase 2, document requests (the Tipo di visura form: the only place with a CAPTCHA).
    documents_pending: list[dict] = []
    documents_unconfirmed: list[dict] = []
    if request_documents and results_list:
        log.info("Fase 2 (documenti): richieste visura%s", " + soggetto" if visura_soggetto else "")
        try:
            await _request_visura_documents(
                page, page_logger, results_list, bene_comune_indices, tipo_visura, visura_soggetto, search
            )
        except CaptchaRequired as e:
            # Keep what was extracted from the pages and flag the pending requests for a human, instead of reporting a
            # plain success.
            needs_human = str(e)
            log.warning("Richiesta documento in attesa di un operatore (CAPTCHA): %s", e)
        except Exception as e:
            log.error("Errore richiesta documenti: %s", e)
        documents_pending = _pending_documents(results_list)
        documents_unconfirmed = _unconfirmed_documents(results_list)
    elif not request_documents:
        log.info("Fase 2 saltata (richiedi_documenti=false): solo pagine HTML")

    # --- Download PDFs from Richieste page ---
    downloaded_pdfs = []
    if extract_intestati and request_documents and results_list:
        try:
            downloaded_pdfs = await _download_richieste_documents(page, page_logger)
        except Exception as e:
            log.warning("Errore download PDF da Richieste: %s", e)

    elapsed = time.time() - time0
    log.info(
        "[green]Visura completata[/green] in %.1fs — %d immobili, %d intestati, %d soppressi saltati, %d PDF scaricati",
        elapsed,
        len(immobili),
        len(all_intestati),
        skipped_soppresso,
        len(downloaded_pdfs),
    )

    result = {
        "immobili": immobili,
        "results": results_list,
        "total_results": len(immobili),
        "intestati": all_intestati,
        "skipped_soppresso": skipped_soppresso,
        "downloaded_pdfs": downloaded_pdfs,
        "page_visits": page_logger.page_visits,
        **(
            {"immobili_intestatari": [e for r in results_list for e in r.get("immobili_intestatari", [])]}
            if any("immobili_intestatari" in r for r in results_list)
            else {}
        ),
        **({"documents_pending": documents_pending} if documents_pending else {}),
        **({"documents_unconfirmed": documents_unconfirmed} if documents_unconfirmed else {}),
        **({"needs_human": needs_human} if needs_human else {}),
    }

    return result


async def _resubmit_search_for_immobili_list(
    page,
    page_logger,
    provincia,
    comune,
    sezione,
    foglio,
    particella,
    tipo_catasto,
    subalterno,
    sezione_urbana,
):
    """Re-submit the property search to restore the immobili list.

    After submitting "Visura Per Immobile" or "Visura per Soggetto", SISTER
    loses the session state for the immobili list. We need to re-navigate
    from SceltaServizio and re-submit the search to get the radio buttons back.

    Returns a fresh radio_buttons locator.
    """
    log.info("Ri-eseguendo ricerca per ripristinare lista immobili...")

    # the subject step may have left another office selected: set the property's province again
    await _set_office(page, page_logger, provincia)

    await page.get_by_role("link", name="Immobile").click()
    await page.wait_for_load_state("networkidle", timeout=30000)

    await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)

    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)
    if comune_value:
        await page.locator(await _comune_selector(page)).select_option(comune_value)

    selected = await _select_sezione(page, comune, sezione)
    sezione_urbana = _urban_section_fallback(selected, sezione, sezione_urbana)

    if sezione_urbana:
        sez_urb = page.locator("input[name='sezUrb']")
        if await sez_urb.count() > 0:
            await sez_urb.fill(str(sezione_urbana).upper())

    await page.locator("input[name='foglio']").fill(str(foglio))
    await page.locator("input[name='particella1']").fill(str(particella))
    if subalterno:
        await page.locator("input[name='subalterno1']").fill(str(subalterno))

    await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)

    await page.locator("input[name='scelta'][value='Ricerca']").click()
    await page.wait_for_load_state("networkidle", timeout=30000)

    # Handle "Conferma Assenza Subalterno" if it appears
    try:
        conferma = page.locator("input[name='confAssSub'][value='Conferma']")
        if await conferma.count() > 0:
            await conferma.click()
            await page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass

    radio_buttons = page.locator("input[type='radio'][property='visImmSel'], input[type='radio'][name='visImmSel']")
    count = await radio_buttons.count()
    log.info("Lista immobili ripristinata: %d radio buttons", count)
    return radio_buttons


async def _navigate_back_to_immobili_list(page):
    """Navigate back to the immobili list (AssenzaSubalterno.do) from any sub-page.

    Stops as soon as the page has radio buttons (visImmSel) — that's the immobili list.
    """
    for _attempt in range(5):
        # Check if we're on the immobili list by looking for radio buttons
        radios = page.locator("input[type='radio'][property='visImmSel'], input[type='radio'][name='visImmSel']")
        if await radios.count() > 0:
            log.debug("Tornati alla lista immobili (%d radio) — %s", await radios.count(), page.url)
            return

        current = page.url

        # Try the annullaConf button first (specific to InoltraRichiestaVis.do)
        annulla_btn = page.locator("input[name='annullaConf'][value='Indietro']")
        if await annulla_btn.count() > 0:
            log.debug("Cliccando annullaConf Indietro da %s", current)
            await annulla_btn.click()
            await page.wait_for_load_state("networkidle", timeout=15000)
            continue

        # Try standard Indietro from IndietroVisImmSogg (intestati page back)
        indietro_vis = page.locator("form[action*='IndietroVisImmSogg'] input[type='submit']")
        if await indietro_vis.count() > 0:
            log.debug("Cliccando IndietroVisImmSogg da %s", current)
            await indietro_vis.click()
            await page.wait_for_load_state("networkidle", timeout=15000)
            continue

        # Generic Indietro — but NOT the one that goes to IndietroDatiImm (search form)
        back_btn = page.locator("input[name='indietro'][value='Indietro']")
        if await back_btn.count() > 0:
            # Check if this Indietro leads to the search form — don't click it
            parent_form = page.locator("form[action*='IndietroDatiImm'] input[name='indietro']")
            if await parent_form.count() > 0:
                log.debug("Indietro verso search form (IndietroDatiImm) — non cliccare, siamo sulla lista")
                return
            log.debug("Cliccando Indietro generico da %s", current)
            await back_btn.first.click()
            await page.wait_for_load_state("networkidle", timeout=15000)
            continue

        log.warning("Nessun bottone Indietro trovato su %s", current)
        break

    log.warning("Navigazione indietro completata — URL corrente: %s", page.url)


_TIPO_VISURA_VALUES = {"completa": "0", "storica_analitica": "3", "storica_sintetica": "4"}


async def _set_visura_form_defaults(page, tipo_visura="completa"):
    """Set default options on the SceltaVisuraImmSogg form.

    Defaults:
      - Con intestati: selected (required for XML format)
      - Tipo visura: Completa (tipoVisura=0), or Storica Analitica (3) / Storica Sintetica (4) when requested
      - Formato documento: XML (tipoDocFornitura=XML)
      - richiesta in differita: checked (differita=1)

    Uses JS evaluate for radio buttons that may be hidden by SISTER's
    dynamic form logic (XML option is only visible with certain combinations).
    """
    value = _TIPO_VISURA_VALUES.get(tipo_visura)
    if value is None:
        raise ValueError(f"tipo_visura sconosciuto: {tipo_visura!r} (usa {', '.join(_TIPO_VISURA_VALUES)})")
    await page.evaluate(
        """(value) => {
        // Select "Con intestati" first (required for XML format to be visible)
        const conIntestati = document.querySelector('input[name="intestati"][value="1"]');
        if (conIntestati && !conIntestati.checked) {
            conIntestati.click();
        }

        // Tipo visura (Completa=0, Storica Analitica=3, Storica Sintetica=4)
        const tipo = document.querySelector('input[name="tipoVisura"][value="' + value + '"]');
        if (tipo) {
            tipo.click();
        }

        // Trigger the JS that shows/hides format options
        if (typeof checkPdfXml === 'function') checkPdfXml(true);
        if (typeof tipoVisuradisplayPdf === 'function' && tipo) tipoVisuradisplayPdf(tipo.value);

        // Formato documento → XML
        const xml = document.querySelector('input[name="tipoDocFornitura"][value="XML"]');
        if (xml) {
            xml.parentElement.style.display = '';
            xml.checked = true;
        }

        // richiesta in differita → checked
        const differita = document.querySelector('input[name="differita"]');
        if (differita && !differita.checked) {
            differita.checked = true;
        }
    }""",
        value,
    )
    log.info("Form defaults: Con intestati, %s, XML, Differita", tipo_visura)


def _select_richieste(
    richieste_meta: list[dict], *, since: str = "", known: frozenset | set = frozenset()
) -> list[dict]:
    """The Richieste rows to download: requested on/after ``since`` (ISO date) and not stored yet.

    ``known`` holds ``(richiesta_del, oggetto)`` pairs of the documents already in the database. Without both filters
    every row of the list is returned (what the in-flow download after ``run_visura`` has always done).
    """
    selected = []
    for meta in richieste_meta:
        if since and (_iso_request_date(meta.get("richiesta_del", "")) or "0000-00-00") < since:
            continue
        if (meta.get("richiesta_del", ""), meta.get("oggetto", "")) in known:
            continue
        selected.append(meta)
    return selected


async def _known_richieste() -> set[tuple[str, str]]:
    """``(requested_at, subject)`` of every document already stored (empty when the database is unavailable)."""
    from sqlalchemy import text

    from .database import _get_session_factory

    try:
        async with _get_session_factory()() as session:
            from .database import _format_requested

            rows = await session.execute(
                text("SELECT requested_at, subject_text FROM document WHERE requested_at IS NOT NULL")
            )
            return {(_format_requested(r[0]) or "", r[1] or "") for r in rows}
    except Exception as e:
        log.warning("Documenti gia' scaricati non leggibili (%s): nessun filtro", e)
        return set()


async def _known_richieste_ids(request_ids: set[str]) -> set[str]:
    """Return portal download IDs already present in canonical or original document filenames."""
    if not request_ids:
        return set()
    from sqlalchemy import text

    from .database import _get_session_factory

    clauses = []
    params = {}
    for index, request_id in enumerate(sorted(request_ids)):
        marker_key = f"marker_{index}"
        document_key = f"document_{index}"
        clauses.append(f"(strpos(file_name, :{marker_key}) > 0 OR strpos(file_name, :{document_key}) > 0)")
        params[marker_key] = f"_T{request_id}_"
        params[document_key] = f"DOC_{request_id}"
    statement = text("SELECT file_name FROM document WHERE " + " OR ".join(clauses))
    try:
        async with _get_session_factory()() as session:
            filenames = [str(row[0] or "") for row in (await session.execute(statement, params)).all()]
    except Exception as exc:  # noqa: BLE001 - exact-ID checks fail open; the document writer still deduplicates files.
        log.warning("Download IDs gia' presenti non leggibili (%s)", type(exc).__name__)
        return set()
    return {
        request_id
        for request_id in request_ids
        if any(f"_T{request_id}_" in filename or f"DOC_{request_id}" in filename for filename in filenames)
    }


class RichiesteDownloadResult(list):
    """Downloaded document rows plus priced Richieste rows held for explicit consent."""

    def __init__(self, documents=(), *, blocked_paid=()):
        super().__init__(documents)
        self.blocked_paid = list(blocked_paid)


def _is_free_receipt_row(meta: dict) -> bool:
    """Only an explicitly zero-cost receipt is safe to save without paid-step consent."""
    if "ricevuta" not in str(meta.get("oggetto") or "").casefold():
        return False
    raw_cost = re.sub(r"[^0-9,.-]", "", str(meta.get("costo") or ""))
    if not raw_cost:
        return False
    if "," in raw_cost:
        raw_cost = raw_cost.replace(".", "").replace(",", ".")
    try:
        return Decimal(raw_cost) == Decimal("0")
    except InvalidOperation:
        return False


def _parse_richieste_cost(value: Any) -> Decimal | None:
    raw = re.sub(r"[^0-9,.-]", "", str(value or ""))
    if not raw:
        return None
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _paid_save_cost_matches(meta: dict, expected_amount: Decimal, expected_row_cost: str) -> bool:
    current_text = str(meta.get("costo") or "").strip()
    if current_text != str(expected_row_cost or "").strip():
        return False
    current_amount = _parse_richieste_cost(current_text)
    if current_amount is None:
        return not current_text
    return current_amount == expected_amount


# Richieste categories that hold a document with a Salva link. The page opens on "espletate" of the first day in the
# list only; SISTER moves a request to "prelevate" as soon as its document has been picked up, so a request placed
# in a run that did not save the file is only visible there.
_RICHIESTE_VIEWS = ("espletate", "prelevate")


async def _open_richieste_view(page, view: str) -> None:
    """Show one Richieste category over the whole period ("Intero periodo", combo value ``-``)."""
    await page.check(f"input[name='radioCount'][value='{view}']")
    await page.select_option("select[name='comboGiorni']", value="-")
    await page.click("input[name='metodo'][value='Aggiorna']")
    await page.wait_for_load_state("networkidle", timeout=30000)


async def _download_richieste_documents(
    page,
    page_logger,
    *,
    since: str = "",
    skip_known: bool = False,
    request_ids: set[str] | None = None,
    parse_mortgage_notes: bool = False,
    _paid_request_authorization: dict | None = None,
    _paid_click_callback=None,
) -> list[dict]:
    """Navigate to the Richieste page, extract metadata, download and rename files.

    1. Scrapes the Richieste table for metadata (Oggetto, timestamp, idRichiesta)
    2. Downloads each document from the "salva" column
    3. Reads a P7M's signed XML payload in memory (without creating a sibling XML file)
    4. Parses XML/PDF for structured data
    5. Renames the downloaded file using the shared cadastral filename convention
    6. Persists the document and parsed metadata to the database

    Returns a list of dicts with download info.
    """
    from .database import OUTPUTS_DIR

    # Navigate to Richieste page
    richieste_link = page.locator("a:has-text('Richieste')")
    if await richieste_link.count() == 0:
        await _navigate_to_scelta_servizio(page, page_logger)
        richieste_link = page.locator("a:has-text('Richieste')")

    if await richieste_link.count() == 0:
        log.warning("Link Richieste non trovato")
        return RichiesteDownloadResult()

    href = await richieste_link.get_attribute("href")
    if not href:
        return RichiesteDownloadResult()

    if not href.startswith("http"):
        href = "https://sister3.agenziaentrate.gov.it" + href
    await page.goto(href, timeout=30000)
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "richieste")

    # --- Step 1: Extract table metadata using BS4, for every category and the whole period ---
    # Unfiltered calls (the in-flow download after run_visura, the web button) keep reading the page as it opens: the
    # whole history of both categories would be downloaded again. ``since``/``skip_known`` and explicit request IDs
    # make the wider scan safe.
    request_ids = {
        value
        for raw_value in (request_ids or set())
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value := str(raw_value).strip())
    }
    paid_request_id = ""
    paid_expected_amount = None
    paid_expected_row_cost = ""
    if _paid_request_authorization is not None:
        paid_request_id = str(_paid_request_authorization.get("portal_request_id") or "").strip()
        paid_expected_row_cost = str(_paid_request_authorization.get("expected_row_cost") or "").strip()
        try:
            paid_expected_amount = Decimal(str(_paid_request_authorization.get("amount"))).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("paid_save_quote_amount_invalid") from exc
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", paid_request_id)
            or request_ids != {paid_request_id}
            or paid_expected_amount <= 0
            or _paid_click_callback is None
        ):
            raise ValueError("paid_save_authorization_invalid")
    explicit_request_filter = bool(request_ids)
    views = _RICHIESTE_VIEWS if (since or skip_known or request_ids) else ("",)
    richieste_meta: list[dict] = []
    seen_ids: set[str] = set()
    current_view = ""
    for view in views:
        if view:
            await _open_richieste_view(page, view)
            current_view = view
            await page_logger.log(page, f"richieste_{view}")
        for meta in _parse_richieste_table(await page.content()):
            if meta["id_richiesta"] in seen_ids:
                continue
            seen_ids.add(meta["id_richiesta"])
            richieste_meta.append({**meta, "vista": view})
    log.info("Richieste trovate: %d", len(richieste_meta))
    if explicit_request_filter:
        if skip_known:
            request_ids -= await _known_richieste_ids(request_ids)
        richieste_meta = [
            meta
            for meta in richieste_meta
            if meta["id_richiesta"] in request_ids
            and (not since or (_iso_request_date(meta.get("richiesta_del", "")) or "0000-00-00") >= since)
        ]
        log.info("Richieste richieste per ID da scaricare: %d", len(richieste_meta))
    elif since or skip_known:
        known = await _known_richieste() if skip_known else set()
        richieste_meta = _select_richieste(richieste_meta, since=since, known=known)
        log.info(
            "Richieste da scaricare (dal %s%s): %d",
            since or "inizio",
            ", non gia' salvate" if skip_known else "",
            len(richieste_meta),
        )

    if not richieste_meta:
        return RichiesteDownloadResult()

    known_ids = await _known_richieste_ids(
        {str(meta.get("id_richiesta") or "") for meta in richieste_meta if meta.get("id_richiesta")}
    )
    blocked_paid = []
    safe_meta = []
    for meta in richieste_meta:
        if meta.get("id_richiesta") in known_ids:
            continue
        if paid_request_id and meta.get("id_richiesta") == paid_request_id:
            if not _paid_save_cost_matches(meta, paid_expected_amount, paid_expected_row_cost):
                blocked_paid.append(
                    {
                        "id_richiesta": paid_request_id,
                        "oggetto": meta.get("oggetto") or "",
                        "costo": meta.get("costo") or "",
                        "reason": "paid_quote_amount_changed",
                    }
                )
            else:
                safe_meta.append(meta)
            continue
        if _is_free_receipt_row(meta):
            safe_meta.append(meta)
            continue
        blocked_paid.append(
            {
                "id_richiesta": meta.get("id_richiesta") or None,
                "oggetto": meta.get("oggetto") or "",
                "richiesta_del": meta.get("richiesta_del") or "",
                "costo": meta.get("costo") or "",
                "reason": "paid_confirmation_required",
            }
        )
    richieste_meta = safe_meta
    if not richieste_meta:
        log.warning(
            "Salva bloccato: %d righe Richieste richiedono conferma del passaggio a pagamento", len(blocked_paid)
        )
        return RichiesteDownloadResult(blocked_paid=blocked_paid)

    # Documents live under FILES_BASE (what the web UI reads); fall back to <outputs>/documents
    docs_dir = os.getenv("FILES_BASE") or os.path.join(OUTPUTS_DIR, "documents")
    os.makedirs(docs_dir, exist_ok=True)
    links_dir = os.getenv("DOCUMENT_LINKS_DIR") or os.path.join(OUTPUTS_DIR, "document_links")

    # --- Step 2: Download each document ---
    downloaded = []

    for meta in richieste_meta:
        salva_href = meta.get("salva_href", "")
        if not salva_href:
            continue

        id_richiesta = meta.get("id_richiesta", "")
        oggetto = meta.get("oggetto", "")
        richiesta_del = meta.get("richiesta_del", "")
        formato = meta.get("formato", "")

        orig_filename = ""
        temp_path = ""
        try:
            if meta["vista"] != current_view:
                await _open_richieste_view(page, meta["vista"])
                current_view = meta["vista"]
            if paid_request_id:
                live_rows = _parse_richieste_table(await page.content(), include_pending=True)
                live_row = next((row for row in live_rows if row.get("id_richiesta") == paid_request_id), None)
                if (
                    live_row is None
                    or not live_row.get("salva_href")
                    or not _paid_save_cost_matches(live_row, paid_expected_amount, paid_expected_row_cost)
                ):
                    raise ValueError("paid_save_row_changed_before_click")
                anchors = page.locator(f"a[href*='idRichiesta={paid_request_id}']")
                hrefs = await anchors.evaluate_all("elements => elements.map(element => element.href)")
                save_indexes = [index for index, href in enumerate(hrefs) if "salva" in str(href).casefold()]
                if len(save_indexes) != 1:
                    raise ValueError("paid_save_link_missing_or_ambiguous")
                link = anchors.nth(save_indexes[0])
            else:
                # Find and click the salva link for this idRichiesta.
                link = page.locator(f"a[href*='idRichiesta={id_richiesta}'][href*='salva']")
                if await link.count() == 0:
                    link = page.locator(f"a[href*='{id_richiesta}']")
                if await link.count() == 0:
                    log.warning("Link salva non trovato per idRichiesta=%s", id_richiesta)
                    continue

            async with page.expect_download(timeout=60000) as download_info:
                await link.first.click()
                if paid_request_id:
                    await _paid_click_callback()
            download = await download_info.value
            orig_filename = download.suggested_filename or f"DOC_{id_richiesta}.dat"

            # Determine extension from the original filename or the portal's
            # format label. An empty label must not create a bare "." suffix.
            file_ext = os.path.splitext(orig_filename)[1].lower()
            if not file_ext:
                format_match = re.search(r"\b(p7m|xml|pdf|zip)\b", formato.lower())
                file_ext = f".{format_match.group(1)}" if format_match else ".dat"
            file_format = file_ext.lstrip(".").upper()

            # Save temporarily so the content can determine its canonical name.
            temp_stem = f".sister_download_{id_richiesta}_{time.time_ns()}"
            temp_path = os.path.join(docs_dir, f"{temp_stem}{file_ext}")
            await download.save_as(temp_path)
            if os.path.getsize(temp_path) == 0:
                # a *differita* request answers its Salva link with an empty body until SISTER has produced it:
                # keep nothing, so the next run (``skip_known``) still sees the request as to download
                os.remove(temp_path)
                temp_path = ""
                log.warning("Documento non ancora pronto (0 byte): %s (id=%s)", oggetto[:50], id_richiesta)
                continue

            parsed = None
            if file_format == "P7M":
                # The signed content is read in memory: only the .p7m is kept in the documents folder.
                if _p7m_payload(temp_path):
                    parsed = _parse_visura_xml(temp_path)
            elif file_format == "XML":
                parsed = _parse_visura_xml(temp_path)
            elif file_format == "PDF":
                if parse_mortgage_notes:
                    parsed = await asyncio.to_thread(_parse_ispezione_ipotecaria_pdf, temp_path)
                if not parsed:
                    parsed = await asyncio.to_thread(_parse_visura_pdf, temp_path)

            if file_ext == ".dat":
                parsed = await asyncio.to_thread(_parse_elenco_immobili_dat, temp_path)
                parsed = dict(parsed or {})
                parsed["tipo"] = "elenco_immobili"
                parsed["request_ref"] = parsed.get("request_ref") or id_richiesta or None
                requested_date = _iso_request_date(richiesta_del)
                parsed["requested_at"] = parsed.get("requested_at") or requested_date or None
                parsed["request_year"] = parsed.get("request_year") or (
                    int(requested_date[:4]) if requested_date else None
                )

            canonical_stem = _descriptive_filename(
                parsed or {}, oggetto=oggetto, request_id=id_richiesta, requested_at=richiesta_del
            )
            final_stem = _unique_document_stem(
                docs_dir,
                canonical_stem,
                file_ext,
                parsed=parsed or {},
                request_id=id_richiesta,
                requested_at=richiesta_del,
            )
            final_filename = f"{final_stem}{file_ext}"
            save_path = os.path.join(docs_dir, final_filename)
            os.replace(temp_path, save_path)
            temp_path = ""

            source_filename = os.path.basename(orig_filename) or f"DOC_{id_richiesta}{file_ext}"
            try:
                source_link = _link_source_filename(source_filename, save_path, links_dir, id_richiesta)
            except OSError as link_error:
                # A link directory problem should not discard a valid download.
                source_link = None
                log.warning("Impossibile creare il collegamento sorgente %s: %s", source_filename, link_error)
            file_size = os.path.getsize(save_path)

            log.info(
                "[%d/%d] Scaricato: %s (%s, %d bytes) — %s",
                len(downloaded) + 1,
                len(richieste_meta),
                final_filename,
                file_format,
                file_size,
                oggetto[:50],
            )

            doc_info = {
                "filename": final_filename,
                "original_filename": orig_filename,
                "path": save_path,
                "file_format": file_format,
                "file_size": file_size,
                "oggetto": oggetto,
                "richiesta_del": richiesta_del,
                "id_richiesta": id_richiesta,
                "source_link": source_link,
                "parsed_data": parsed,
            }

            if parsed:
                log.info(
                    "  Dati: %s F.%s P.%s Sub.%s — %d intestati",
                    parsed.get("tipo", ""),
                    parsed.get("foglio", ""),
                    parsed.get("particella", ""),
                    parsed.get("subalterno", ""),
                    len(parsed.get("intestati", [])),
                )

            downloaded.append(doc_info)

        except Exception as e:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            log.warning("Errore download %s (id=%s): %s", oggetto[:40], id_richiesta, e)

    # --- Step 3: Persist to database ---
    try:
        await _save_documents_to_db(downloaded)
    except Exception as e:
        log.warning("Errore salvataggio documenti in DB: %s", e)

    log.info("[green]%d/%d documenti scaricati[/green] da Richieste", len(downloaded), len(richieste_meta))
    return RichiesteDownloadResult(downloaded, blocked_paid=blocked_paid)


def _parse_richieste_table(html_content: str, *, include_pending: bool = False) -> list[dict]:
    """Parse the ConsultazioneRichieste table HTML into structured metadata.

    Returns a list of dicts with keys:
      richiesta_del, oggetto, formato, costo, salva_href, id_richiesta
    """
    soup = BeautifulSoup(html_content, "html.parser")

    # Find the table with "Richiesta del" header
    target_table = None
    for table in soup.find_all("table"):
        ths = table.find_all("th")
        headers = [th.get_text(strip=True) for th in ths]
        if "Richiesta del" in headers:
            target_table = table
            break

    if not target_table:
        return []

    results = []
    for tr in target_table.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue

        richiesta_del = tds[0].get_text(strip=True).replace("\xa0", " ")
        oggetto = tds[1].get_text(strip=True)
        formato = tds[2].get_text(strip=True)
        costo = tds[3].get_text(strip=True) if len(tds) > 3 else ""

        # Find the exact request ID on any row action; only Salva means the document is currently available.
        salva_href = ""
        id_richiesta = ""
        for td in tds:
            for a in td.find_all("a"):
                href = a.get("href", "")
                if not id_richiesta:
                    import urllib.parse

                    parsed_url = urllib.parse.urlparse(href)
                    params = urllib.parse.parse_qs(parsed_url.query)
                    id_richiesta = params.get("idRichiesta", [""])[0]
                if "salva" in href.casefold():
                    salva_href = href
                    break
            if salva_href:
                break

        if not id_richiesta:
            id_match = re.search(r"[?&]idRichiesta=([A-Za-z0-9_-]{1,64})", str(tr), flags=re.IGNORECASE)
            if id_match:
                id_richiesta = id_match.group(1)

        if not salva_href and (not include_pending or not id_richiesta):
            continue

        parsed_row = {
            "richiesta_del": richiesta_del,
            "oggetto": oggetto,
            "formato": formato,
            "costo": costo,
            "salva_href": salva_href,
            "id_richiesta": id_richiesta,
        }
        if include_pending:
            parsed_row.update(status="available" if salva_href else "requested", row_text=tr.get_text(" ", strip=True))
        results.append(parsed_row)

    return results


def _richieste_register_pair(row: dict) -> tuple[str, str] | None:
    """Extract RP/RG only when the Richieste row labels both register numbers explicitly."""
    text = str(row.get("row_text") or row.get("oggetto") or "")
    rp = re.search(
        r"(?:registro\s+particolare|\bR\.?P\.?)\s*(?:n(?:umero)?\.?\s*)?[:#-]?\s*0*(\d+)", text, re.IGNORECASE
    )
    rg = re.search(r"(?:registro\s+generale|\bR\.?G\.?)\s*(?:n(?:umero)?\.?\s*)?[:#-]?\s*0*(\d+)", text, re.IGNORECASE)
    if not rp or not rg:
        return None
    return rp.group(1).lstrip("0") or "0", rg.group(1).lstrip("0") or "0"


async def _read_richieste_request_row(page, request_id: str, page_logger=None) -> dict:
    """Read one exact Richieste row without opening or saving its document, then restore the prior page when possible."""
    request_id = str(request_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
        raise ValueError("invalid_portal_request_id")
    try:
        before_html = await page.content()
    except Exception:
        before_html = ""
    try:
        before_values = [
            str(value)
            for value in await page.locator("input[name='noteSelezionate']").evaluate_all(
                "elements => elements.map(element => element.value)"
            )
        ]
    except Exception:
        before_values = []

    richieste_link = page.locator("a:has-text('Richieste')")
    if await richieste_link.count() == 0:
        await _navigate_to_scelta_servizio(page, page_logger)
        richieste_link = page.locator("a:has-text('Richieste')")
    if await richieste_link.count() == 0:
        raise RuntimeError("richieste_link_missing")
    href = await richieste_link.get_attribute("href")
    if not href:
        raise RuntimeError("richieste_link_href_missing")
    if not href.startswith("http"):
        href = "https://sister3.agenziaentrate.gov.it" + href
    await page.goto(href, timeout=30000)
    await page.wait_for_load_state("networkidle", timeout=30000)
    if page_logger is not None:
        await page_logger.log(page, "richieste_quote")

    matches: list[dict] = []
    seen_ids: set[str] = set()
    for view in _RICHIESTE_VIEWS:
        await _open_richieste_view(page, view)
        if page_logger is not None:
            await page_logger.log(page, f"richieste_quote_{view}")
        for row in _parse_richieste_table(await page.content(), include_pending=True):
            found_id = str(row.get("id_richiesta") or "")
            if found_id != request_id or found_id in seen_ids:
                continue
            seen_ids.add(found_id)
            matches.append({**row, "vista": view})

    restored = False
    for _ in range(len(_RICHIESTE_VIEWS) + 3):
        try:
            current_html = await page.content()
            current_values = [
                str(value)
                for value in await page.locator("input[name='noteSelezionate']").evaluate_all(
                    "elements => elements.map(element => element.value)"
                )
            ]
        except Exception:
            current_html = ""
            current_values = []
        if (before_values and current_values == before_values) or (before_html and current_html == before_html):
            restored = True
            break
        if not hasattr(page, "go_back"):
            break
        try:
            await page.go_back(wait_until="networkidle", timeout=30000)
        except Exception:
            break
    if restored and page_logger is not None:
        await page_logger.log(page, "richieste_quote_return")

    unique = {row["id_richiesta"]: row for row in matches}
    return {
        "row": next(iter(unique.values())) if len(unique) == 1 else None,
        "ambiguous": len(unique) > 1,
        "page_restored": restored,
        "page_visits": page_logger.page_visits if page_logger is not None else [],
    }


def _filename_token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]+", "_", str(value or "")).strip("_-")


def _descriptive_filename(parsed: dict, *, oggetto: str = "", request_id: str = "", requested_at: str = "") -> str:
    """Return the canonical SISTER basename for a downloaded document.

    Property example: ``vi_sto_PA_FG134_PT122_SUB21``
    Subject example: ``vs_sin_<cf>_RA_CE``: the queried province (and the comune code when the query
    was limited to one) separates the results of different offices for the same person. The cadastre is always
    named: ``CE`` both (the default when the document does not say), ``CF`` buildings, ``CT`` land. A
    storica/sintetica visura whose "situazione al" date is not the request date adds it (``..._CE_al2022-06-04``).
    """
    tipo = (parsed.get("tipo") or "").lower()
    subtype = (parsed.get("visura_subtype") or "").lower()
    cadastre_type = (parsed.get("tipo_catasto") or "").upper()
    province = _filename_token(parsed.get("provincia", "")).upper()
    foglio = _filename_token(parsed.get("foglio", ""))
    particella = _filename_token(parsed.get("particella", ""))
    subalterno = _filename_token(parsed.get("subalterno", ""))
    oggetto_lower = oggetto.lower()

    if tipo in {"ispezione_ipotecaria", "titolo_telematico"}:
        parts = ["isp"]
        if province:
            parts.append(province)
        if foglio:
            parts.append(f"FG{foglio}")
        if particella:
            parts.append(f"PT{particella}")
        if subalterno:
            parts.append(f"SUB{subalterno}")
        request_token = _filename_token(request_id)
        request_date = _iso_request_date(requested_at)
        if request_token:
            parts.append(f"T{request_token}")
        if request_date:
            parts.append(request_date[:4])
        registro_particolare = _filename_token(parsed.get("registro_particolare", ""))
        if registro_particolare:
            parts.append(f"RP{registro_particolare}")
        if len(parts) > 1:
            return "_".join(parts)

    if "soggetto" in tipo or "soggetto" in oggetto_lower:
        if "storic" in subtype:
            view = "sto"
        elif "sintetic" in subtype:
            view = "sin"
        else:
            view = "att"
        identifier = _filename_token(parsed.get("codice_fiscale") or parsed.get("identificativo", "")).upper()
        if not identifier:
            match = re.search(r"(?<![A-Z0-9])([A-Z0-9]{16}|\d{11})(?![A-Z0-9])", oggetto.upper())
            identifier = match.group(1) if match else ""
        if identifier:
            category = {"E": "CE", "F": "CF", "T": "CT"}.get(cadastre_type, "CE")
            parts = [f"vs_{view}", identifier]
            if province:
                parts.append(province)
            comune_code = _filename_token(parsed.get("codice_comune", "")).upper()
            if comune_code:
                parts.append(comune_code)
            if category:
                parts.append(category)
            situation = _iso_request_date(parsed.get("situazione_al", ""))
            requested = _iso_request_date(requested_at)
            if situation and requested and situation != requested and view in {"sto", "sin"}:
                parts.append(f"al{situation}")
            return "_".join(parts)

    if tipo == "elenco_immobili" and (foglio or particella):
        parts = ["el_imm"]
        if province:
            parts.append(province)
        if foglio:
            parts.append(f"FG{foglio}")
        if particella:
            parts.append(f"PT{particella}")
        request_ref = _filename_token(parsed.get("request_ref") or request_id)
        if request_ref:
            parts.append(request_ref)
        request_year = parsed.get("request_year")
        if not request_year:
            request_date = _iso_request_date(parsed.get("requested_at") or requested_at)
            request_year = request_date[:4] if request_date else ""
        if request_year:
            parts.append(str(request_year))
        return "_".join(parts)

    if tipo in {"visura_fabbricati", "visura_terreni"} or (foglio and particella):
        if "storic" in subtype:
            view = "sto"
        elif "sintetic" in subtype:
            view = "sin"
        else:
            view = "att"
        is_terreni = tipo == "visura_terreni" or cadastre_type == "T"
        parts = [f"vi_{view}" + ("_ter" if is_terreni else "")]
        if province:
            parts.append(province)
        if foglio:
            parts.append(f"FG{foglio}")
        if particella:
            parts.append(f"PT{particella}")
        if subalterno:
            parts.append(f"SUB{subalterno}")
        if len(parts) > 1:
            return "_".join(parts)

    # Preserve a useful SISTER label for document classes without parsed XML
    # identifiers, while keeping every stored download unique and traceable.
    label = _filename_token(oggetto)[:80]
    if not label:
        label = "documento"
    return f"{label}_{_filename_token(request_id)}" if request_id else label


def _iso_request_date(value: str) -> str:
    """ISO date of a portal timestamp: ``06/10/2026 16:08`` (or ``20261006``, ``2026-10-06``) -> ``2026-10-06``."""
    text_value = str(value or "")
    match = (
        re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", text_value)
        or re.fullmatch(r"\s*(\d{4})(\d{2})(\d{2})\s*", text_value)
        or re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", text_value)
    )
    if not match:
        return ""
    first, month, last = match.groups()
    day, year = (last, first) if len(first) == 4 else (first, last)
    try:
        return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
    except ValueError:
        return ""


_DATE_SUFFIX_RE = re.compile(r"_\d{4}-\d{2}-\d{2}")


def _document_key(stem: str) -> str:
    """Stem without its ISO request date: a PDF and a P7M of one document pair even when requested on other days."""
    return _DATE_SUFFIX_RE.sub("", stem, count=1)


def _unique_document_stem(
    docs_dir: str,
    preferred_stem: str,
    file_ext: str,
    *,
    parsed: dict,
    request_id: str,
    requested_at: str = "",
) -> str:
    """Canonical name plus the ISO request date (``_2026-10-06``); on collision add the practice id.

    The date is the one of the portal request; the visura's reference date is the fallback. A document without
    either keeps the plain canonical name while it is free.
    """

    def occupied(stem: str) -> bool:
        return os.path.lexists(os.path.join(docs_dir, f"{stem}{file_ext}"))

    date = _iso_request_date(requested_at) or _iso_request_date(parsed.get("situazione_al", ""))
    if date:
        preferred_stem = f"{preferred_stem}_{date}"
    if not occupied(preferred_stem):
        return preferred_stem

    protocol = _filename_token(parsed.get("protocollo", ""))
    year = _filename_token(parsed.get("anno", ""))
    if not year and parsed.get("situazione_al"):
        year_match = re.search(r"(\d{4})$", str(parsed["situazione_al"]))
        year = year_match.group(1) if year_match else ""
    if protocol:
        suffix = protocol.upper()
        if year:
            suffix += f"_{year}"
    else:
        suffix = f"DOC_{_filename_token(request_id)}" if request_id else "DOC"

    candidate = f"{preferred_stem}_{suffix}"
    ordinal = 2
    while occupied(candidate):
        candidate = f"{preferred_stem}_{suffix}_{ordinal}"
        ordinal += 1
    return candidate


def _link_source_filename(source_filename: str, target_path: str, links_dir: str, request_id: str) -> str:
    """Create a legacy-name symlink pointing to the canonical document file."""
    source_filename = os.path.basename(source_filename)
    if not source_filename:
        source_filename = f"DOC_{request_id}"
    os.makedirs(links_dir, exist_ok=True)
    target_abs = os.path.abspath(target_path)
    stem, ext = os.path.splitext(source_filename)
    request_token = _filename_token(request_id) or "download"
    ordinal = 0

    while True:
        if ordinal == 0:
            link_path = os.path.join(links_dir, source_filename)
        elif ordinal == 1:
            link_path = os.path.join(links_dir, f"{stem}_{request_token}{ext}")
        else:
            link_path = os.path.join(links_dir, f"{stem}_{request_token}_{ordinal}{ext}")

        if not os.path.lexists(link_path):
            try:
                os.symlink(target_abs, link_path)
                return link_path
            except FileExistsError:
                # Another downloader may have created the alias after our check.
                ordinal += 1
                continue

        if os.path.islink(link_path):
            current = os.readlink(link_path)
            current_abs = os.path.abspath(os.path.join(os.path.dirname(link_path), current))
            if current_abs == target_abs:
                return link_path
            if not os.path.exists(link_path):
                # Repair a broken source alias in place.
                os.unlink(link_path)
                try:
                    os.symlink(target_abs, link_path)
                    return link_path
                except FileExistsError:
                    ordinal += 1
                    continue

        # Keep an existing file or link intact and add a deterministic suffix.
        ordinal += 1


def _p7m_payload(file_path: str) -> bytes | None:
    """Return the signed content of a P7M file without writing anything to disk."""
    from aecs4u_crypto import P7MError, extract_p7m_payload

    try:
        with open(file_path, "rb") as f:
            payload = extract_p7m_payload(f.read())
        return payload or None
    except P7MError as e:
        log.warning("Estrazione P7M fallita %s: %s", file_path, e)
    except Exception as e:
        log.warning("Errore estrazione P7M %s: %s", file_path, e)
    return None


# Large Visure per Soggetto exceed 50 kB; the column is unbounded text, so only a runaway file is cut.
XML_CONTENT_LIMIT = 5_000_000


def _parse_visura_xml(file_path: str) -> dict | None:
    """Parse a SISTER visura XML file and extract structured data.

    Handles both plain .xml and .p7m (signed XML) files.
    P7M files are first extracted via aecs4u-crypto (CMS payload extraction).
    """
    try:
        payload = None
        # P7M: read the signed content in memory; parsing must not leave files in the documents folder
        if file_path.lower().endswith(".p7m"):
            payload = _p7m_payload(file_path)
            if payload is None:
                log.warning("Fallback: tentativo parsing diretto P7M %s", file_path)

        if payload is not None:
            content = payload.decode("utf-8", errors="ignore")
        else:
            content = open(file_path, "r", encoding="utf-8", errors="ignore").read()

        soup = BeautifulSoup(content, "xml")
        if not soup.find():
            soup = BeautifulSoup(content, "html.parser")

        result = {
            "tipo": "",
            "provincia": "",
            "comune": "",
            "foglio": "",
            "particella": "",
            "subalterno": "",
            "sezione_urbana": "",
            "tipo_catasto": "",
            "intestati": [],
            "immobile": {},
            "classamento": [],
            "indirizzo": "",
            "xml_content": content[:XML_CONTENT_LIMIT],
        }

        # Determine document type and subtype from XML root element and TitoloVisura
        titolo_tag = soup.find("TitoloVisura")
        titolo = (titolo_tag.get("Titolo", "") if titolo_tag else "").lower()
        # SituazioneAl="20260604" → "04/06/2026"
        situazione_raw = titolo_tag.get("SituazioneAl", "") if titolo_tag else ""
        if len(situazione_raw) == 8 and situazione_raw.isdigit():
            result["situazione_al"] = f"{situazione_raw[6:8]}/{situazione_raw[4:6]}/{situazione_raw[0:4]}"
        else:
            result["situazione_al"] = situazione_raw or None

        def _subtype_from_titolo(t: str) -> str:
            if "complet" in t:
                return "storica_completa"
            if "storic" in t and "analitic" in t:
                return "storica_analitica"
            if "storic" in t and "sintetic" in t:
                return "storica_sintetica"
            if "storic" in t:
                return "storica"
            if "attual" in t and "sintetic" in t:
                return "sintetica"
            if "attual" in t:
                return "attuale"
            return ""

        if (
            soup.find("VisuraFabbricatiStorica")
            or soup.find("VisuraFabbricatiAttuale")
            or soup.find("VisuraFabbricati")
        ):
            result["tipo"] = "visura_fabbricati"
            result["tipo_catasto"] = "F"
            result["visura_subtype"] = _subtype_from_titolo(titolo)
        elif (
            soup.find("VisuraTerreniStorica")
            or soup.find("VisuraTerreniAttuale")
            or soup.find("VisuraTerrenoStorica")
            or soup.find("VisuraTerrenoAttuale")
            or soup.find("VisuraTerreno")
        ):
            result["tipo"] = "visura_terreni"
            result["tipo_catasto"] = "T"
            result["visura_subtype"] = _subtype_from_titolo(titolo)
        elif soup.find("VisuraSoggetto") or soup.find("VisuraSoggettoStorica") or soup.find("VisuraSoggettoAttuale"):
            result["tipo"] = "visura_soggetto"
            result["visura_subtype"] = _subtype_from_titolo(titolo)
        else:
            result["tipo"] = "visura"

        # Extract property identifiers from DatiRichiesta attributes
        dati_rich = soup.find("DatiRichiesta")
        if dati_rich:
            result["provincia"] = dati_rich.get("Provincia", "")
            result["comune"] = dati_rich.get("Comune", "")
            result["codice_comune"] = dati_rich.get("CodiceComune", "")
            result["foglio"] = dati_rich.get("Foglio", "")
            result["particella"] = dati_rich.get("ParticellaNum", "") or dati_rich.get("Particella", "")
            result["subalterno"] = dati_rich.get("Subalterno", "")
            result["sezione_urbana"] = dati_rich.get("SezUrbana", "") or dati_rich.get("SezCensuaria", "")
            result["tipo_catasto"] = dati_rich.get("TipoCatasto", "") or result["tipo_catasto"]
            result["protocollo"] = dati_rich.get("Protocollo", "")
            result["anno"] = dati_rich.get("Anno", "")

        # A subject visura identifies its queried party separately from the
        # owners listed for the returned properties.
        # (SoggettoPNF is a legal entity: Denominazione + partita IVA, no first/last name)
        soggetto = soup.find("SoggettoPF") or soup.find("SoggettoPNF") or soup.find("SoggettoPG")
        if soggetto:
            identifier = (
                (
                    soggetto.get("CodiceFiscale")
                    or soggetto.get("PartitaIVA")
                    or soggetto.get("PIVA")
                    or soggetto.get("Identificativo")
                    or ""
                )
                .strip()
                .upper()
            )
            if identifier:
                result["identificativo"] = identifier
                if len(identifier) == 16:
                    result["codice_fiscale"] = identifier

        # Extract immobile data from IdentificativoDefinitivo + DatiClassamento
        for id_def in soup.find_all("IdentificativoDefinitivo"):
            attrs = dict(id_def.attrs)
            if attrs.get("Foglio") and not result["foglio"]:
                result["foglio"] = attrs.get("Foglio", "")
                result["particella"] = attrs.get("ParticellaNum", "") or attrs.get("Particella", "")
                result["subalterno"] = attrs.get("Subalterno", "")
                result["sezione_urbana"] = attrs.get("SezUrbana", "")
            partita_el = id_def.find("Partita")
            if partita_el and partita_el.string:
                attrs["Partita"] = partita_el.string.strip()
            if attrs.get("Foglio"):
                result["immobile"] = attrs
                break

        # Extract classamento (Fabbricati)
        for class_el in soup.find_all("DatiClassamentoF"):
            entry = dict(class_el.attrs)
            partita_el = class_el.find("Partita")
            if partita_el and partita_el.string:
                entry["Partita"] = partita_el.string.strip()
            result["classamento"].append(entry)

        # Extract classamento (Terreni)
        for class_el in soup.find_all("DatiClassamentoT"):
            result["classamento"].append(dict(class_el.attrs))

        # Extract indirizzo
        indirizzo_el = soup.find("IndirizzoImm")
        if indirizzo_el and indirizzo_el.string:
            result["indirizzo"] = indirizzo_el.string.strip()

        # Extract intestati from Intestato elements (attributes + children)
        # (the historical documents also list the former owners under StoriaIntestazione: not the current ones)
        for intestato_el in soup.find_all("Intestato"):
            if intestato_el.find_parent("StoriaIntestazione") is not None:
                continue
            intestato = dict(intestato_el.attrs)
            for child in intestato_el.children:
                if hasattr(child, "name") and child.name:
                    if child.string:
                        intestato[child.name] = child.string.strip()
                    elif child.attrs:
                        intestato[child.name] = dict(child.attrs)
            if intestato:
                result["intestati"].append(intestato)

        # Also check IntestazioneAttuale for Soggetto elements
        for sogg_el in soup.find_all("Soggetto"):
            sogg = dict(sogg_el.attrs)
            for child in sogg_el.children:
                if hasattr(child, "name") and child.name and child.string:
                    sogg[child.name] = child.string.strip()
            if sogg:
                result["intestati"].append(sogg)

        return result

    except Exception as e:
        log.warning("Errore parsing XML %s: %s", file_path, e)
        return None


def _parse_visura_pdf(file_path: str) -> dict | None:
    """Extract document type and metadata from a SISTER visura PDF using pdftotext.

    Returns a dict in the same shape as _parse_visura_xml, or None on failure.
    Only the fields reliably present in PDF output are populated:
    tipo, visura_subtype, tipo_catasto, provincia, comune, foglio, particella,
    subalterno, sezione_urbana, indirizzo, situazione_al.
    """
    import re as _re
    import subprocess

    try:
        text = subprocess.check_output(["pdftotext", file_path, "-"], stderr=subprocess.DEVNULL, text=True, timeout=15)
    except Exception as e:
        log.debug("_parse_visura_pdf: pdftotext failed for %s: %s", file_path, e)
        return None

    t = text.lower()

    # --- document type + subtype ---
    def _subtype(t: str) -> str:
        if "storica" in t and "sintetica" in t:
            return "storica_sintetica"
        if "storica" in t and "analitica" in t:
            return "storica_analitica"
        if "storica" in t and "completa" in t:
            return "storica_completa"
        if "storica" in t:
            return "storica"
        if "attuale" in t and "sintetica" in t:
            return "sintetica"
        if "attuale" in t:
            return "attuale"
        return ""

    tipo: str | None = None
    subtype = ""
    tipo_catasto: str | None = None

    if "per soggetto" in t or "visura soggetto" in t:
        tipo = "visura_soggetto"
        subtype = _subtype(t)
    elif "fabbricat" in t or "urbano" in t:
        tipo = "visura_fabbricati"
        subtype = _subtype(t)
        tipo_catasto = "F"
    elif "terren" in t:
        tipo = "visura_terreni"
        subtype = _subtype(t)
        tipo_catasto = "T"
    else:
        tipo = "visura"

    result: dict = {"tipo": tipo, "visura_subtype": subtype or None, "tipo_catasto": tipo_catasto}

    # --- situazione al (reference date) ---
    m = _re.search(r"situazione[^\d]+(\d{2}/\d{2}/\d{4})", t)
    if m:
        result["situazione_al"] = m.group(1)

    # a subject visura covers one province: the sigla printed after the cadastral code of any immobile ("(H199) (RA)"),
    # and one scope: "Terreni e Fabbricati siti in ..." (E), "Fabbricati siti in ..." (F), "Terreni siti in ..." (T)
    if tipo == "visura_soggetto":
        m = _re.search(r"\([A-Z]\d{3}\)\s*\(([A-Z]{2})\)", text)
        if m:
            result["provincia"] = m.group(1)
        m = _re.search(r"(Terreni e Fabbricati|Fabbricati|Terreni)\s+siti\s+in", text)
        if m:
            result["tipo_catasto"] = {"Terreni e Fabbricati": "E", "Fabbricati": "F", "Terreni": "T"}[m.group(1)]

    # --- provincia + comune from "Direzione Provinciale di <Comune>" header ---
    m = _re.search(r"direzione provinciale di ([A-Z][A-Za-zÀ-ÿ '\-]+)\b", text)
    if m:
        result["comune"] = m.group(1).strip().upper()

    # --- coordinates (catasto documents only) ---
    if tipo in ("visura_fabbricati", "visura_terreni"):
        # "Comune di RAVENNA (H199) (RA)"
        m = _re.search(r"Comune di ([A-Z][A-Z ]+)\s*\([A-Z0-9]+\)\s*\(([A-Z]{2})\)", text)
        if m:
            result["comune"] = m.group(1).strip()
            result["provincia"] = m.group(2)

        # Foglio / Particella / Subalterno
        m = _re.search(r"Foglio[:\s]+(\d+)", text, _re.IGNORECASE)
        if m:
            result["foglio"] = m.group(1)
        m = _re.search(r"Particella[:\s]+(\d+)", text, _re.IGNORECASE)
        if m:
            result["particella"] = m.group(1)
        m = _re.search(r"Subalterno[:\s]+(\d+)", text, _re.IGNORECASE)
        if m:
            result["subalterno"] = m.group(1)

        m = _re.search(r"Indirizzo[:\s]+([A-Z]{2,}[^\n]{5,60})", text)
        if m:
            result["indirizzo"] = m.group(1).strip()

    return result


def _parse_elenco_immobili_dat(file_path: str) -> dict:
    """Parse the fixed-width SISTER ``el_imm_*.dat`` property-list export.

    Each detail row is a 500-character record followed by its line ending. The
    positions below follow the legacy SISTER layout; text fields are kept as
    printed and numeric identifiers have only their padding zeroes removed.
    """
    import re as _re
    from pathlib import Path

    path = Path(file_path)
    text = path.read_bytes().decode("latin-1", errors="replace")

    def _field(value: str, *, zero_is_empty: bool = False) -> str:
        value = value.strip()
        if not value:
            return ""
        if value.isdigit():
            number = value.lstrip("0")
            if zero_is_empty and not number:
                return ""
            return number or "0"
        return value

    records: list[dict[str, Any]] = []
    rejected_records = 0
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        row = line[:500]
        if len(row) < 419 or row[498:500].upper() != "D3":
            rejected_records += 1
            continue

        floors = [value for value in (row[84:88].strip(), row[88:92].strip(), row[92:96].strip()) if value]
        records.append(
            {
                "row_number": line_number,
                "comune_code": row[3:7].strip(),
                "section": row[7:11].strip(),
                "sheet": _field(row[11:15]),
                "parcel": _field(row[15:20]),
                "denominator": _field(row[20:24], zero_is_empty=True),
                "subunit": _field(row[24:28], zero_is_empty=True),
                "address": row[28:78].strip(),
                "civic_number": _field(row[78:84], zero_is_empty=True),
                "floors": floors,
                "staircase": row[96:97].strip(),
                "interior": row[97:101].strip(),
                "description": row[101:401].strip(),
                "map_sheet_number": _field(row[401:409], zero_is_empty=True),
                "map_sheet_date": row[409:417].strip(),
                "unit_kind": row[418:419].strip(),
            }
        )

    filename_meta = _re.match(
        r"el_imm_(?P<province>[A-Z]{2})_FG(?P<sheet>[^_]+)_PT(?P<parcel>[^_]+)",
        path.name,
        _re.IGNORECASE,
    )
    request_meta = _re.match(
        r"el_imm_(?P<province>[A-Z]{2})_FG(?P<sheet>[^_]+)_PT(?P<parcel>[^_]+)_"
        r"(?P<request_ref>[^_]+)_(?P<request_year>\d{4})_"
        r"(?P<requested_at>\d{4}-\d{2}-\d{2})(?:_\d+)?$",
        path.stem,
        _re.IGNORECASE,
    )
    first = records[0] if records else {}
    province = filename_meta.group("province").upper() if filename_meta else ""
    return {
        "tipo": "elenco_immobili",
        "provincia": province or None,
        "foglio": (first.get("sheet") or (filename_meta.group("sheet") if filename_meta else "")) or None,
        "particella": (first.get("parcel") or (filename_meta.group("parcel") if filename_meta else "")) or None,
        "request_ref": request_meta.group("request_ref") if request_meta else None,
        "request_year": int(request_meta.group("request_year")) if request_meta else None,
        "requested_at": request_meta.group("requested_at") if request_meta else None,
        "comune_code": first.get("comune_code") or None,
        "record_count": len(records),
        "rejected_record_count": rejected_records,
        "records": records,
    }


def _parse_ispezione_ipotecaria_pdf(file_path: str) -> dict | None:
    """Extract searchable data and complete sections from a SISTER inspection PDF."""
    import re as _re
    import subprocess

    try:
        text = subprocess.check_output(
            ["pdftotext", "-layout", file_path, "-"], stderr=subprocess.DEVNULL, text=True, timeout=30
        )
    except Exception as e:
        log.debug("_parse_ispezione_ipotecaria_pdf: pdftotext failed for %s: %s", file_path, e)
        return None

    text = text.replace("\x00", "").replace("\x0c", "\n")
    lines = [line.rstrip() for line in text.splitlines()]
    searchable = "\n".join(lines)
    if not searchable.strip():
        return None

    if not _re.search(
        r"ispezion\w*\s+(?:ipotecari\w*|delle\s+formalita)|"
        r"nota\s+di\s+(?:iscrizione|trascrizione|annotazione)|"
        r"elenco\s+sintetico\s+delle\s+formalita",
        searchable,
        re.IGNORECASE,
    ):
        return None

    def _search(pattern: str, source: str = searchable, flags: int = _re.IGNORECASE) -> str | None:
        match = _re.search(pattern, source, flags)
        return match.group(1).strip() if match else None

    kind = "ispezione"
    # The title (notarial act) is delivered under a cover that names its note: "Ispezione ... per titolo telematico",
    # "Nota di Trascrizione - Titolo telematico". A summary list only says "Presenza Titolo Telematico".
    title_cover = _re.search(
        r"per\s+titolo\s+telematico|nota\s+di\s+(iscrizione|trascrizione|annotazione)\s*-\s*titolo\s+telematico",
        searchable,
        _re.IGNORECASE,
    )
    if title_cover:
        kind = "titolo_telematico"
    elif _re.search(r"nota\s+di\s+trascrizione", searchable, _re.IGNORECASE):
        kind = "nota_trascrizione"
    elif _re.search(r"nota\s+di\s+iscrizione", searchable, _re.IGNORECASE):
        kind = "nota_iscrizione"
    elif _re.search(r"nota\s+di\s+annotazione", searchable, _re.IGNORECASE):
        kind = "nota_annotazione"

    result: dict = {
        # A title is its own document type (catalogue category "Titolo Telematico"); notes and lists stay inspections.
        "tipo": "titolo_telematico" if kind == "titolo_telematico" else "ispezione_ipotecaria",
        "inspection_document_type": kind,
        "raw_text": searchable.strip(),
        "sections": [],
        "formalities": [],
    }

    result["inspection_number"] = _search(r"\bn\.\s*T1?\s*(\d+)\s+del\s+\d{2}/\d{2}/\d{4}")
    result["inspection_date"] = _search(r"\bn\.\s*T1?\s*\d+\s+del\s+(\d{2}/\d{2}/\d{4})")
    result["office"] = _search(r"Ufficio Provinciale di\s+([^\n-]+)") or _search(r"Direzione Provinciale di\s+([^\n]+)")
    result["document_date"] = _search(r"\bData\s+(\d{2}/\d{2}/\d{4})")
    result["document_time"] = _search(r"\bOra\s+(\d{2}:\d{2}:\d{2})")
    result["requester"] = _search(r"\bRichiedente\s+(.+?)(?=\s+Tassa\s+versata\b|\n|$)")
    result["requester_cf"] = _search(r"per conto di\s*\n?\s*([A-Z0-9]{16})")
    result["inspection_mode"] = _search(r"^(Ispezione telematica[^\n]*)", flags=_re.IGNORECASE | _re.MULTILINE)
    result["request_reason"] = _search(r"^\s*Motivazione\s+([^\n]+)", flags=_re.IGNORECASE | _re.MULTILINE)
    result["fee"] = _search(r"Tassa versata\s+([^\n]+)")
    result["period_from"] = _search(r"Periodo informatizzato dal\s+(\d{2}/\d{2}/\d{4})")
    result["period_to"] = _search(r"Periodo informatizzato dal\s+\d{2}/\d{2}/\d{4}\s+al\s+(\d{2}/\d{2}/\d{4})")

    municipality = _re.search(
        r"Comune(?:\s+di)?\s+(?:[A-Z0-9]{4}\s*-\s*)?([A-ZÀ-ÖØ-Ý'’ .-]+?)\s*" r"(?:\([A-Z0-9]{4}\)\s*)?\(([A-Z]{2})\)",
        searchable,
        _re.IGNORECASE,
    )
    if municipality:
        result["comune"] = municipality.group(1).strip(" .-").upper()
        result["provincia"] = municipality.group(2).upper()

    cadastre = _search(r"Tipo catasto\s*:\s*([^\n]+)") or _search(r"\bCatasto\s+((?:FABBRICATI|TERRENI))")
    if cadastre:
        result["tipo_catasto"] = "T" if "terren" in cadastre.casefold() else "F"
    for field, pattern in (
        ("foglio", r"\bFoglio\s*:?\s*(\d+)"),
        ("particella", r"\bParticella\s*:?\s*(\d+)"),
        ("subalterno", r"\bSubalterno\s*:?\s*(\d+)"),
        ("sezione_urbana", r"\bSezione urbana\s+([A-Z0-9]+)"),
    ):
        value = _search(pattern)
        if value:
            result[field] = value

    for field, pattern in (
        ("registro_generale", r"Registro generale n\.\s*(\d+)"),
        ("registro_particolare", r"Registro particolare n\.\s*(\d+)"),
        ("presentazione", r"Presentazione n\.\s*(\d+)\s+del\s+(\d{2}/\d{2}/\d{4})"),
    ):
        match = _re.search(pattern, searchable, _re.IGNORECASE)
        if match:
            result[field] = " ".join(part.strip() for part in match.groups() if part)

    # Capture the report's formality list, including each line of its description.
    start_re = _re.compile(
        r"^\s*(\d+)\.\s+(ISCRIZIONE|TRASCRIZIONE|ANNOTAZIONE)\s+del\s+(\d{2}/\d{2}/\d{4})"
        r"\s*-\s*Registro Particolare\s+(\d+)\s+Registro Generale\s+(\d+)",
        _re.IGNORECASE,
    )
    starts = [(i, start_re.match(line)) for i, line in enumerate(lines)]
    starts = [(i, match) for i, match in starts if match]
    for idx, (line_no, match) in enumerate(starts):
        end = starts[idx + 1][0] if idx + 1 < len(starts) else len(lines)
        block = [line.strip() for line in lines[line_no:end] if line.strip()]
        details = block[1:]
        official = None
        repertory = None
        for line in details:
            official_match = _re.search(r"Pubblico ufficiale\s+(.+?)\s+Repertorio\s+(.+)$", line, _re.IGNORECASE)
            if official_match:
                official = official_match.group(1).strip()
                repertory = official_match.group(2).strip()
                break
        result["formalities"].append(
            {
                "number": match.group(1),
                "type": match.group(2).upper(),
                "date": match.group(3),
                "registro_particolare": match.group(4),
                "registro_generale": match.group(5),
                "public_official": official,
                "repertory": repertory,
                "description": next(
                    (line for line in details if "derivante da" in line.casefold() or " - " in line), ""
                ),
                "details": details,
            }
        )

    # Retain all A-D material and also split aligned label/value pairs for easier use.
    section_re = _re.compile(r"^\s*Sezione\s+([ABCD])\s*[-–]\s*(.+?)\s*$", _re.IGNORECASE)
    section_starts = [(i, section_re.match(line)) for i, line in enumerate(lines)]
    section_starts = [(i, match) for i, match in section_starts if match]
    for idx, (line_no, match) in enumerate(section_starts):
        end = section_starts[idx + 1][0] if idx + 1 < len(section_starts) else len(lines)
        section_lines = [line.rstrip() for line in lines[line_no + 1 : end] if line.strip()]
        fields = []
        for line in section_lines:
            pair = _re.match(r"^\s{1,}(.+?)\s{2,}(\S.*)$", line)
            if pair:
                label = pair.group(1).strip()
                value = pair.group(2).strip()
                if label and value and len(label) <= 90:
                    fields.append({"label": label, "value": value})
        result["sections"].append(
            {
                "code": match.group(1).upper(),
                "title": match.group(2).strip(),
                "content": "\n".join(section_lines),
                "fields": fields,
            }
        )

    return result


async def _persist_flattened_xml(session, document_id: int, content: str | None) -> None:
    """Store XML elements and attributes in the archive's element tree, then fill the typed tables from it."""
    if not content:
        return

    from sqlalchemy import delete, select

    from .visura_xml_models import DocumentXmlAttribute, DocumentXmlNode

    payload = content.replace("\x00", "").encode("utf-8", "replace")
    try:
        from lxml import etree

        root = etree.fromstring(
            payload,
            etree.XMLParser(recover=True, resolve_entities=False, no_network=True),
        )
    except (etree.XMLSyntaxError, ValueError):
        return
    if root is None:
        return

    node_ids = select(DocumentXmlNode.id).where(DocumentXmlNode.document_id == document_id)
    await session.execute(delete(DocumentXmlAttribute).where(DocumentXmlAttribute.node_id.in_(node_ids)))
    await session.execute(delete(DocumentXmlNode).where(DocumentXmlNode.document_id == document_id))

    def local_tag(tag: str) -> str:
        return etree.QName(tag).localname if isinstance(tag, str) else str(tag)

    async def visit(element, parent_id: int | None, ordinal: int) -> None:
        node = DocumentXmlNode(
            document_id=document_id,
            parent_id=parent_id,
            ordinal=ordinal,
            tag=local_tag(element.tag),
            text=(element.text or "").strip() or None,
        )
        session.add(node)
        await session.flush()
        for name, value in element.attrib.items():
            session.add(DocumentXmlAttribute(node_id=node.id, name=local_tag(name), value=value))
        for child_ordinal, child in enumerate(element):
            await visit(child, node.id, child_ordinal)

    await visit(root, None, 0)

    # the same XML into the typed tables (properties, owners, ownership acts); a document the typed reader cannot
    # place keeps its node tree, and a failure there must not lose the document
    from .xml_ingest import ingest_visura_xml

    try:
        async with session.begin_nested():
            await ingest_visura_xml(session, document_id, content)
    except Exception as exc:  # noqa: BLE001
        log.warning("Tabelle tipizzate non popolate per il documento %s: %s", document_id, exc)


async def _persist_elenco_immobili_extraction(session, document_id: int, parsed: dict, source_path: str) -> int | None:
    """Upsert the fixed-width property-list parse into the document extraction archive."""
    from datetime import datetime, timezone
    from pathlib import Path

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from .db_models import DocumentExtraction, DocumentExtractionPayload

    if not parsed or not parsed.get("records"):
        return None

    extracted_at = datetime.now(timezone.utc)
    extraction_id = (
        await session.execute(
            pg_insert(DocumentExtraction)
            .values(
                document_id=document_id,
                provider="sister",
                model="elenco_immobili_fixed_width",
                schema_name="sister.elenco_immobili",
                schema_version="1",
                run_id="native-parser-v1",
                workflow_id="documents_import",
                output_path=Path(source_path).name,
                extracted_at=extracted_at,
                created_at=extracted_at,
            )
            .on_conflict_do_update(
                constraint="uq_document_extraction_run",
                set_={
                    "provider": "sister",
                    "model": "elenco_immobili_fixed_width",
                    "schema_version": "1",
                    "workflow_id": "documents_import",
                    "output_path": Path(source_path).name,
                    "extracted_at": extracted_at,
                },
            )
            .returning(DocumentExtraction.id)
        )
    ).scalar_one()
    await session.execute(
        pg_insert(DocumentExtractionPayload)
        .values(extraction_id=extraction_id, structured_data=parsed)
        .on_conflict_do_update(
            index_elements=[DocumentExtractionPayload.extraction_id],
            set_={"structured_data": parsed},
        )
    )
    return int(extraction_id)


async def _save_documents_to_db(documents: list[dict]) -> None:
    """Persist downloaded documents to the ``document`` table (+ archived XML text), skipping duplicates."""

    from pathlib import Path

    from sqlalchemy import text

    from .database import _get_session_factory, is_db_writable
    from .db_models import Document, DocumentContent
    from .document_scope import subject_search_scope
    from .reference import clean, ensure_lookup, get_or_create_cadastral_unit
    from .result_parsers import parse_it_date, parse_it_datetime

    if not is_db_writable():
        return
    session_factory = _get_session_factory()
    saved = 0
    skipped = 0
    async with session_factory() as session:
        for doc in documents:
            parsed = doc.get("parsed_data") or {}
            foglio = parsed.get("foglio", "")
            particella = parsed.get("particella", "")
            subalterno = parsed.get("subalterno", "")
            doc_type = parsed.get("tipo", "")
            # the database keeps the file name only; the documents directory is configuration
            file_name = Path(doc.get("path") or doc.get("filename") or "").name or doc.get("filename", "")
            if file_name.casefold().startswith("el_imm_"):
                doc_type = "elenco_immobili"
            reference_date = parse_it_date(parsed.get("situazione_al"))

            # Ispezione PDFs are separate records and notes for the same parcel must
            # not be deduplicated by cadastral coordinates.
            if doc_type in {"ispezione_ipotecaria", "titolo_telematico", "elenco_immobili"}:
                existing = await session.execute(
                    text("SELECT id FROM document WHERE file_name = :name LIMIT 1"), {"name": file_name}
                )
                existing_row = existing.first()
                if existing_row:
                    doc["document_id"] = int(existing_row.id)
                    if doc_type == "elenco_immobili":
                        existing_document = await session.get(Document, int(existing_row.id))
                        if existing_document is not None:
                            if existing_document.document_type != doc_type:
                                existing_document.document_type = await ensure_lookup(
                                    session, "document_type", doc_type
                                )
                            if not existing_document.cadastral_unit_id and (foglio or particella):
                                existing_document.cadastral_unit_id = await get_or_create_cadastral_unit(
                                    session,
                                    cadastre_type=parsed.get("tipo_catasto"),
                                    province=parsed.get("provincia"),
                                    municipality=parsed.get("comune"),
                                    section=parsed.get("sezione_urbana"),
                                    sheet=foglio,
                                    parcel=particella,
                                )
                            existing_document.requested_at = (
                                parse_it_datetime(parsed.get("requested_at")) or existing_document.requested_at
                            )
                            session.add(existing_document)
                            await _persist_elenco_immobili_extraction(
                                session,
                                int(existing_row.id),
                                parsed,
                                doc.get("path") or file_name,
                            )
                    skipped += 1
                    continue
            # Other document types retain the property-level duplicate check: the same file, or the same kind of
            # document (visura subtype and reference date) for the same property. A planimetry or an older visura
            # of the unit is a different document and must not hide a new one.
            elif foglio and particella:
                existing = await session.execute(
                    text(
                        "SELECT d.id FROM document d LEFT JOIN cadastral_unit u ON u.id = d.cadastral_unit_id"
                        " WHERE d.file_name = :name"
                        " OR (u.sheet = :f AND u.parcel = :p AND u.subunit IS NOT DISTINCT FROM :s"
                        "     AND d.document_type = :t"
                        "     AND d.view_subtype IS NOT DISTINCT FROM CAST(:v AS VARCHAR)"
                        "     AND d.reference_date IS NOT DISTINCT FROM CAST(:d AS DATE))"
                        " LIMIT 1"
                    ),
                    {
                        "name": file_name,
                        "f": foglio,
                        "p": particella,
                        "s": clean(subalterno),
                        "t": doc_type,
                        "v": parsed.get("visura_subtype") or None,
                        "d": reference_date,
                    },
                )
                existing_row = existing.fetchone()
                if existing_row:
                    doc["document_id"] = int(existing_row.id)
                    log.debug(
                        "Documento duplicato saltato: %s F.%s P.%s Sub.%s", doc_type, foglio, particella, subalterno
                    )
                    skipped += 1
                    continue

            xml_content = parsed.get("xml_content")
            search_scope = (
                subject_search_scope(file_name, request_province=parsed.get("provincia"))
                if doc_type == "visura_soggetto"
                else None
            )
            unit_id = None
            if xml_content or foglio or particella:
                unit_id = await get_or_create_cadastral_unit(
                    session,
                    cadastre_type=parsed.get("tipo_catasto"),
                    province=parsed.get("provincia"),
                    municipality=parsed.get("comune"),
                    sheet=foglio,
                    parcel=particella,
                    subunit=subalterno,
                    section=parsed.get("sezione_urbana"),
                )
            row = Document(
                document_type=await ensure_lookup(session, "document_type", doc_type),
                file_format=clean(str(doc.get("file_format") or "").upper()),
                file_name=file_name,
                file_size=doc.get("file_size"),
                subject_text=clean(doc.get("oggetto")),
                requested_at=parse_it_datetime(doc.get("richiesta_del") or parsed.get("requested_at")),
                cadastral_unit_id=unit_id,
                view_subtype=clean(parsed.get("visura_subtype")),
                reference_date=reference_date,
                subject_search_scope=(
                    search_scope["search_scope"] if search_scope and search_scope["search_scope"] != "unknown" else None
                ),
                subject_search_province=(search_scope["search_province"] or None) if search_scope else None,
            )
            session.add(row)
            await session.flush()  # get row.id before creating children
            doc["document_id"] = int(row.id)
            if xml_content:
                session.add(DocumentContent(document_id=row.id, content=xml_content.replace("\x00", "")))
                await session.flush()
            await _persist_flattened_xml(session, row.id, xml_content)
            if doc_type == "elenco_immobili":
                await _persist_elenco_immobili_extraction(session, row.id, parsed, doc.get("path") or file_name)

            saved += 1
        await session.commit()
    log.info("Documenti: %d salvati, %d duplicati saltati", saved, skipped)


async def _find_intestati_button(page):
    """Locate the Intestati submit button on the page."""
    selectors = [
        "input[name='intestati'][value='Intestati']",
        "input[value='Intestati']",
        "input[name='intestati']",
        "button:has-text('Intestati')",
        "input[type='submit'][value*='ntestat']",
        "*[value='Intestati']",
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if await locator.count() > 0:
                return locator.first
        except Exception:
            continue
    return None


def _extract_intestati_from_page(html_content: str) -> list[dict]:
    """Extract intestati table rows from a page's HTML content."""
    soup = BeautifulSoup(html_content, "html.parser")
    intestati_keywords = {"Cognome", "Nome", "Nominativo o denominazione", "Codice fiscale", "Titolarità"}

    for table in soup.find_all("table"):
        headers = [th.get_text(strip=True) for th in table.find_all("th")]
        if any(kw in headers for kw in intestati_keywords):
            rows = []
            for tr in table.find_all("tr"):
                cells = [td.get_text(strip=True) for td in tr.find_all("td")]
                if cells:
                    while len(cells) < len(headers):
                        cells.append("")
                    rows.append(dict(zip(headers, cells)))
            if rows:
                return rows

    # Fallback: try any table that doesn't look like an immobili table
    for table in soup.find_all("table"):
        headers = [th.get_text(strip=True) for th in table.find_all("th")]
        if headers and "Foglio" not in headers and "Particella" not in headers:
            rows = []
            for tr in table.find_all("tr"):
                cells = [td.get_text(strip=True) for td in tr.find_all("td")]
                if cells:
                    while len(cells) < len(headers):
                        cells.append("")
                    rows.append(dict(zip(headers, cells)))
            if rows:
                return rows

    return []


async def _extract_intestati_playwright(page) -> list[dict]:
    """Extract intestati table using Playwright locators (no BS4)."""
    tables = page.locator("table.listaIsp4, table[class*='lista']")
    count = await tables.count()

    for i in range(count):
        table = tables.nth(i)
        headers_els = table.locator("th")
        h_count = await headers_els.count()
        if h_count == 0:
            continue
        headers = []
        for hi in range(h_count):
            headers.append((await headers_els.nth(hi).inner_text()).strip())

        # Check if this is an intestati table
        intestati_keywords = {"Cognome", "Nome", "Nominativo o denominazione", "Codice fiscale", "Titolarità"}
        if not any(kw in headers for kw in intestati_keywords):
            continue

        rows = []
        tr_els = table.locator("tbody tr, tr")
        tr_count = await tr_els.count()
        for ri in range(tr_count):
            td_els = tr_els.nth(ri).locator("td")
            td_count = await td_els.count()
            if td_count == 0:
                continue
            cells = []
            for ci in range(td_count):
                cells.append((await td_els.nth(ci).inner_text()).strip())
            while len(cells) < len(headers):
                cells.append("")
            rows.append(dict(zip(headers, cells)))
        if rows:
            return rows

    return []


async def _extract_visura_immobile_playwright(page) -> dict | None:
    """Extract visura immobile data from the result page using Playwright."""
    result = {}
    try:
        tables = page.locator("table.listaIsp4, table[class*='lista']")
        count = await tables.count()
        for i in range(count):
            table = tables.nth(i)
            html = await table.inner_html(timeout=5000)
            if "Foglio" in html or "Particella" in html or "Categoria" in html or "Rendita" in html:
                parsed = parse_table(html)
                if parsed:
                    result["data"] = parsed
                    break

        # Capture page text for any additional info
        body_text = await page.inner_text("body")
        if "NESSUNA CORRISPONDENZA" in body_text:
            result["error"] = "NESSUNA CORRISPONDENZA TROVATA"
    except Exception as e:
        log.debug("Errore estrazione visura immobile: %s", e)
        result["error"] = str(e)

    return result or None


async def _search_soggetto(
    page,
    codice_fiscale,
    tipo_catasto="E",
    provincia=None,
    comune=None,
    motivo="Esplorazione",
    per_conto_di=None,
):
    import os

    if per_conto_di is None:
        per_conto_di = os.getenv("ADE_USERNAME", "")
    """National search by codice fiscale on the SISTER portal.

    If provincia is None, selects "NAZIONALE" for a nationwide search.
    tipo_catasto: 'E' = both, 'T' = Terreni, 'F' = Fabbricati.
    """
    time0 = time.time()
    page_logger = PageLogger("soggetto")
    prov_label = provincia or "NAZIONALE"
    log.info(
        "[bold]Ricerca soggetto[/bold] CF=%s tipo=%s provincia=%s",
        codice_fiscale,
        tipo_catasto,
        prov_label,
    )

    # STEP 1-3: Cambia Ufficio → NAZIONALE (or the given province) and the "Persona fisica" form; the office already
    # applied by the previous query is kept and the form is reached from the left menu of the current page
    log.info("Navigando a Persona fisica...")
    await _open_search_form(page, page_logger, provincia, "Persona fisica")

    # STEP 4: Select tipo catasto
    log.info("Tipo catasto: [cyan]%s[/cyan]", tipo_catasto)
    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception as e:
        log.warning("Errore selezione tipo catasto: %s", e)

    # STEP 5: search by codice fiscale, or by cognome/nome/data e luogo di nascita (the other inputs are
    # filled from the request's form fields, see _apply_form_fields)
    if codice_fiscale:
        log.info("Codice fiscale: [cyan]%s[/cyan]", codice_fiscale)

        # Click the Codice Fiscale radio button (field name: selDatiAna, value: CF_PF)
        cf_radio = page.locator("input[name='selDatiAna'][value='CF_PF'], input[name='selDatiAna'][value='CF']")
        if await cf_radio.count() == 0:
            cf_radio = page.locator("input[type='radio']").last
        await cf_radio.first.click()

        # Fill the codice fiscale field (field name: cod_fisc_pf)
        cf_field = page.locator("input[name='cod_fisc_pf']")
        if await cf_field.count() == 0:
            cf_field = page.locator("input[name='codFiscale']")
        if await cf_field.count() == 0:
            cf_field = page.locator("input[name='codiceFiscale']")
        await cf_field.click()
        await cf_field.fill(codice_fiscale.upper())
    else:
        log.info("Ricerca per dati anagrafici")
        await page.locator("input[name='selDatiAna'][value='cognome']").check()

    # STEP 5.1: Fill richiedente and motivo
    if per_conto_di:
        richiedente = page.locator("input[name='richiedente']")
        if await richiedente.count() > 0:
            await richiedente.fill(per_conto_di)

    if motivo:
        motivo_field = page.locator("input[name='motivoText']")
        if await motivo_field.count() == 0:
            motivo_field = page.locator("input[name='motivo']")
        if await motivo_field.count() > 0:
            await motivo_field.fill(motivo)

    await _apply_form_fields(page)
    await _select_tipo_richiesta(page)

    # STEP 6: Submit search
    await page_logger.log(page, "form_compilato")
    log.info("Esecuzione ricerca soggetto...")
    ricerca_btn = page.locator("input[name='ricerca'][value='Ricerca']")
    if await ricerca_btn.count() == 0:
        ricerca_btn = page.locator("input[type='submit'][value='Ricerca']")
    await _click_nav(page, ricerca_btn)
    await page_logger.log(page, "risultati_soggetto")

    # STEP 7: Check for errors
    page_text = await page.inner_text("body")
    if "Codice Fiscale non valido" in page_text:
        # SISTER asks "si vuole continuare ugualmente?": a wrong check digit never matches a subject, so do not confirm
        log.warning("Codice fiscale non valido secondo SISTER: %s", codice_fiscale)
        return {
            "soggetto": codice_fiscale,
            "immobili": [],
            "total_results": 0,
            "error": f"{NO_MATCH_ERROR} (codice fiscale non valido secondo SISTER)",
        }
    refinement_error = _criteria_refinement(page_text)
    if refinement_error:
        log.warning("Ricerca %s: SISTER chiede criteri più specifici", codice_fiscale)
        return {
            "soggetto": codice_fiscale,
            "immobili": [],
            "total_results": 0,
            "troppi_risultati": _too_many(page_text),
            "needs_refinement": True,
            "error": refinement_error,
        }
    if "NESSUNA CORRISPONDENZA TROVATA" in page_text:
        elapsed = time.time() - time0
        log.warning("Nessuna corrispondenza trovata (%.1fs)", elapsed)
        return {
            "soggetto": codice_fiscale,
            "immobili": [],
            "total_results": 0,
            "error": "NESSUNA CORRISPONDENZA TROVATA",
        }

    # STEP 8: Extract results table
    log.info("Estraendo risultati soggetto...")
    immobili = []
    try:
        selectors = [
            "table.listaIsp4",
            "table[class*='lista']",
            "table:has(th:text('Foglio'))",
            "table:has(th:text('Comune'))",
            "table",
        ]

        for selector in selectors:
            try:
                table_locator = page.locator(selector)
                count = await table_locator.count()
                if count > 0:
                    for i in range(count):
                        try:
                            table_elem = table_locator.nth(i)
                            table_html = await table_elem.inner_html(timeout=10000)
                            if any(kw in table_html for kw in ("Foglio", "Particella", "Comune", "Provincia")):
                                immobili = parse_table(table_html)
                                log.info("[green]%d risultati[/green] estratti (%s)", len(immobili), selector)
                                break
                        except Exception as e:
                            log.debug("Errore tabella %d: %s", i, e)
                            continue
                    if immobili:
                        break
            except Exception as e:
                log.debug("Errore selettore '%s': %s", selector, e)
                continue
    except Exception as e:
        log.error("Errore estrazione risultati soggetto: %s", e)

    elapsed = time.time() - time0
    log.info(
        "[green]Ricerca soggetto completata[/green] in %.1fs — %d risultati",
        elapsed,
        len(immobili),
    )

    return {
        "soggetto": codice_fiscale,
        "immobili": immobili,
        "total_results": len(immobili),
    }


async def run_visura_soggetto(
    page,
    codice_fiscale,
    tipo_catasto="E",
    provincia=None,
    cognome=None,
    nome=None,
    motivo="Esplorazione",
    per_conto_di=None,
):
    """National search by codice fiscale: the properties of the subject in every province.

    Walks search → homonym → province → Immobili (see ``run_soggetto_immobili``); ``motivo`` and
    ``per_conto_di`` keep their defaults.
    """
    return await run_soggetto_immobili(page, codice_fiscale, tipo_catasto=tipo_catasto, provincia=provincia)


async def _search_persona_giuridica(
    page,
    identificativo,
    tipo_catasto="E",
    provincia=None,
    motivo="Esplorazione",
    per_conto_di=None,
):
    """Search by legal entity (P.IVA or denominazione) on SISTER and stop on the page SISTER answers with.

    identificativo: partita IVA (11 digits) or company name (denominazione).
    If provincia is None, selects "NAZIONALE" for nationwide search.

    For a codice fiscale SISTER usually answers with the *records* page (SceltaOmonimi): one row per registry record that
    carries that code (denominazione, sede, ``omonimoSelezionato`` radio). Those rows are returned in ``immobili`` only
    because they are what the table holds: they are not properties. ``run_visura_persona_giuridica`` opens every record.
    """
    import os

    if per_conto_di is None:
        per_conto_di = os.getenv("ADE_USERNAME", "")

    time0 = time.time()
    page_logger = PageLogger("persona_giuridica")
    prov_label = provincia or "NAZIONALE"
    log.info(
        "[bold]Ricerca persona giuridica[/bold] id=%s tipo=%s provincia=%s",
        identificativo,
        tipo_catasto,
        prov_label,
    )

    # STEP 1-3: Cambia Ufficio → NAZIONALE (or the given province) and the "Persona giuridica" form (see _search_soggetto)
    log.info("Navigando a Persona giuridica...")
    await _open_search_form(page, page_logger, provincia, "Persona giuridica")

    # STEP 4: Select tipo catasto
    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception as e:
        log.warning("Errore selezione tipo catasto: %s", e)

    # STEP 5: Fill the search field
    # PNF form has denominazione and/or codice fiscale/P.IVA fields
    # If the identifier looks like a P.IVA (11 digits) or CF (16 chars), use the CF field
    is_fiscal_code = len(identificativo.strip()) in (11, 16) and identificativo.strip().isalnum()

    if is_fiscal_code:
        log.info("Codice fiscale/P.IVA: [cyan]%s[/cyan]", identificativo)
        # PNF form: radio name="selCfDn" value="CF_PNF", field name="cod_fisc"
        cf_radio = page.locator("input[name='selCfDn'][value='CF_PNF']")
        if await cf_radio.count() == 0:
            cf_radio = page.locator("input[type='radio'][value='CF_PNF']")
        if await cf_radio.count() == 0:
            cf_radio = page.locator("input[type='radio'][value='CF']")
        if await cf_radio.count() > 0:
            await cf_radio.click()

        cf_field = page.locator("input[name='cod_fisc']")
        if await cf_field.count() == 0:
            cf_field = page.locator("input[name='codFiscale']")
        await cf_field.click()
        await cf_field.fill(identificativo.upper())
    else:
        log.info("Denominazione: [cyan]%s[/cyan]", identificativo)
        # PNF form: radio name="selCfDn" value="denominazione" (default/checked)
        denom_radio = page.locator("input[name='selCfDn'][value='denominazione']")
        if await denom_radio.count() > 0:
            await denom_radio.click()

        denom_field = page.locator("input[name='denominazione']")
        await denom_field.click()
        await denom_field.fill(identificativo.upper())

    # STEP 5.1: Fill richiedente and motivo
    if per_conto_di:
        richiedente = page.locator("input[name='richiedente']")
        if await richiedente.count() > 0:
            await richiedente.fill(per_conto_di)
    if motivo:
        motivo_field = page.locator("input[name='motivoText']")
        if await motivo_field.count() == 0:
            motivo_field = page.locator("input[name='motivo']")
        if await motivo_field.count() > 0:
            await motivo_field.fill(motivo)

    await _apply_form_fields(page)
    await _select_tipo_richiesta(page)

    # STEP 6: Submit
    await page_logger.log(page, "form_compilato")
    log.info("Esecuzione ricerca persona giuridica...")
    ricerca_btn = page.locator("input[name='ricerca'][value='Ricerca']")
    if await ricerca_btn.count() == 0:
        ricerca_btn = page.locator("input[type='submit'][value='Ricerca']")
    await ricerca_btn.click()
    await page.wait_for_load_state("networkidle", timeout=60000)
    await page_logger.log(page, "risultati_pnf")

    # STEP 7: Check for errors
    page_text = await page.inner_text("body")
    refinement_error = _criteria_refinement(page_text)
    if refinement_error:
        # more than 400 subjects match: the page is the search form again, not a result. Narrow the search (for a
        # denominazione: provincia_sede / comune_sede; run-list splits it by province on its own)
        log.warning("Ricerca %s: SISTER chiede criteri più specifici", identificativo)
        return {
            "soggetto": identificativo,
            "immobili": [],
            "total_results": 0,
            "troppi_risultati": _too_many(page_text),
            "needs_refinement": True,
            "error": refinement_error,
        }
    if "NESSUNA CORRISPONDENZA TROVATA" in page_text:
        elapsed = time.time() - time0
        log.warning("Nessuna corrispondenza trovata (%.1fs)", elapsed)
        return {
            "soggetto": identificativo,
            "immobili": [],
            "total_results": 0,
            "error": "NESSUNA CORRISPONDENZA TROVATA",
        }

    # STEP 8: Extract results
    immobili = _extract_result_tables(await page.content())
    log.info("[green]%d risultati[/green] estratti", len(immobili))

    elapsed = time.time() - time0
    log.info("[green]Ricerca PNF completata[/green] in %.1fs — %d risultati", elapsed, len(immobili))

    return {
        "soggetto": identificativo,
        "immobili": immobili,
        "total_results": len(immobili),
    }


async def run_elenco_immobili(
    page,
    provincia,
    comune,
    tipo_catasto="T",
    foglio=None,
    sezione=None,
    motivo="Esplorazione",
    per_conto_di=None,
):
    """List all properties in a comune (optionally filtered by foglio).

    Uses the EIMM (Elenco immobili) service on SISTER.
    """
    import os

    if per_conto_di is None:
        per_conto_di = os.getenv("ADE_USERNAME", "")

    time0 = time.time()
    page_logger = PageLogger("elenco_immobili")
    foglio_info = f" F.{foglio}" if foglio else ""
    log.info(
        "[bold]Elenco immobili[/bold] %s/%s%s tipo=%s",
        provincia,
        comune,
        foglio_info,
        tipo_catasto,
    )

    # STEP 1: Navigate and select province
    await _navigate_to_scelta_servizio(page, page_logger)

    provincia_value = await find_best_option_match(page, "select[name='listacom']", provincia)
    if not provincia_value:
        raise Exception(f"Provincia '{provincia}' non trovata")

    await page.locator("select[name='listacom']").select_option(provincia_value)
    await _click_nav(page, page.locator("input[type='submit'][value='Applica']"), 30000)
    await page_logger.log(page, "provincia_applicata")

    # STEP 2: Click "Elenco immobili" in the left menu
    log.info("Navigando a Elenco immobili...")
    await page.get_by_role("link", name="Elenco immobili").click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "elenco_immobili_form")

    # STEP 3: Select tipo catasto
    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception as e:
        log.warning("Errore selezione tipo catasto: %s", e)

    # STEP 4: Select comune (EIMM uses comuneCat, not denomComune)
    comune_selector = "select[name='comuneCat']"
    if await page.locator(comune_selector).count() == 0:
        comune_selector = "select[name='denomComune']"
    comune_value = await find_best_option_match(page, comune_selector, comune)
    if not comune_value:
        raise Exception(f"Comune '{comune}' non trovato per provincia '{provincia}'")
    await page.locator(comune_selector).select_option(comune_value)

    # STEP 4.1: Select sezione (auto-detect if mandatory)
    await _select_sezione(page, comune, sezione)

    # STEP 4.2: Optionally fill foglio
    if foglio:
        log.info("Foglio: [cyan]%s[/cyan]", foglio)
        foglio_field = page.locator("input[name='foglio']")
        if await foglio_field.count() > 0:
            await foglio_field.fill(str(foglio))

    # STEP 5: Submit
    await _apply_form_fields(page)
    await page_logger.log(page, "form_compilato")
    log.info("Esecuzione elenco immobili...")
    await _search_button(page).click()
    await page.wait_for_load_state("networkidle", timeout=60000)
    await page_logger.log(page, "risultati_elenco")
    await _raise_on_form_error(page)

    # SISTER wants a second limitation besides the sheet: list each category group (A..F) in turn
    if "Inserire un'altra limitazione" in await page.inner_text("body"):
        log.info("SISTER richiede un'altra limitazione: elenco per gruppo di categorie")
        grouped: list[dict] = []
        for group in ("A%", "B%", "C%", "D%", "E%", "F%"):
            await page.locator("select[name='categoria']").select_option(group)
            await _search_button(page).click()
            await page.wait_for_load_state("networkidle", timeout=60000)
            if "NESSUNA CORRISPONDENZA TROVATA" not in await page.inner_text("body"):
                grouped.extend(
                    {**row, "categoria_gruppo": group[0]} for row in _extract_result_tables(await page.content())
                )
            if await page.locator("select[name='categoria']").count() == 0:
                await page.go_back()
                await page.wait_for_load_state("networkidle", timeout=60000)
        return {
            "provincia": provincia,
            "comune": comune,
            "foglio": foglio,
            "immobili": grouped,
            "total_results": len(grouped),
            "page_visits": page_logger.page_visits,
        }

    # STEP 6: Check for errors
    page_text = await page.inner_text("body")
    if "NESSUNA CORRISPONDENZA TROVATA" in page_text:
        elapsed = time.time() - time0
        log.warning("Nessuna corrispondenza trovata (%.1fs)", elapsed)
        return {
            "provincia": provincia,
            "comune": comune,
            "foglio": foglio,
            "immobili": [],
            "total_results": 0,
            "error": "NESSUNA CORRISPONDENZA TROVATA",
            "page_visits": page_logger.page_visits,
        }

    # STEP 7: Extract results
    immobili = _extract_result_tables(await page.content())
    log.info("[green]%d immobili[/green] estratti", len(immobili))

    elapsed = time.time() - time0
    log.info("[green]Elenco immobili completato[/green] in %.1fs — %d risultati", elapsed, len(immobili))

    return {
        "provincia": provincia,
        "comune": comune,
        "foglio": foglio,
        "immobili": immobili,
        "total_results": len(immobili),
        "page_visits": page_logger.page_visits,
    }


def _extract_result_tables(page_html: str) -> list:
    """Extract data rows from result tables in SISTER HTML."""
    soup = BeautifulSoup(page_html, "html.parser")
    for table in soup.find_all("table"):
        headers_text = " ".join(th.get_text(strip=True) for th in table.find_all("th"))
        if any(
            kw in headers_text
            for kw in (
                "Foglio",
                "Particella",
                "Comune",
                "Provincia",
                "Denominazione",
                "Nota",
                "Partita",
                "Indirizzo",
                "Fiduciale",
                "Mappa",
            )
        ):
            return _table_rows(table)  # the page is parsed once: not again as a string
    return []


async def _verify_office(page, label: str) -> None:
    """Check the office header SISTER shows after "Applica" against the office that was selected.

    Raises on a clearly different office; only warns when the header cannot be read (page layout changed).
    """
    text = re.sub(r"\s+", " ", await page.inner_text("body"))
    expected = label.replace("Territorio", "").strip().upper()
    national = expected.startswith("NAZIONALE")
    if national and "ambito nazionale" in text.lower():
        return
    match = re.search(r"Ufficio provinciale di:?\s*(.{0,60})", text)
    if not match:
        log.warning("Ufficio '%s' applicato ma intestazione non leggibile: impossibile verificare", label)
        return
    shown = match.group(1).upper()
    if expected not in shown:
        raise Exception(
            f"Ufficio applicato non coerente: atteso '{label}', il portale mostra '{match.group(1).strip()}'"
        )


async def _set_office(page, page_logger, office=None, navigate=True) -> str:
    """Select the SISTER office through "Cambia Ufficio": NAZIONALE when ``office`` is empty, else a provincia.

    The office sets the level of every following query (national for persone, provincial for immobili), so a
    multi-step automation calls this again whenever its next step needs another level. Returns the label of
    the applied office, verified against the header the portal shows.
    """
    if navigate:
        await _navigate_to_scelta_servizio(page, page_logger)
    wanted = office or "NAZIONALE"
    value = await find_best_option_match(page, "select[name='listacom']", wanted)
    if not value:
        raise Exception(f"Provincia '{office}' non trovata" if office else "Opzione NAZIONALE non trovata")
    await page.locator("select[name='listacom']").select_option(value)
    label = await page.locator("select[name='listacom']").evaluate("el => el.options[el.selectedIndex].text")
    _OFFICE_APPLIED.pop(page, None)  # unknown until the portal has accepted and shown it
    await _click_nav(page, page.locator("input[type='submit'][value='Applica']"), 30000)
    await page_logger.log(page, "provincia_applicata")
    await _verify_office(page, label)
    _OFFICE_APPLIED[page] = wanted.strip().upper()
    log.info("Ufficio: [cyan]%s[/cyan] (%s)", label.strip(), "nazionale" if not office else "provinciale")
    return label.strip()


# The office SISTER applied to this tab. It stays on the server for the whole session and the left menu is on every page of
# a flow, so the next query of the same level starts from the page it is on instead of going back to SceltaServizio.
_OFFICE_APPLIED: "weakref.WeakKeyDictionary[Page, str]" = weakref.WeakKeyDictionary()
_DEAD_PAGE_MARKERS = ("login.jsp", "sessione_scaduta", "Logout", "about:blank")


def _on_live_sister_page(url: str) -> bool:
    """The tab shows a page of the logged-in SISTER area (not the login, the expired-session or an empty page)."""
    return "sister3.agenziaentrate.gov.it" in url and not any(marker in url for marker in _DEAD_PAGE_MARKERS)


_SEARCH_FORM_SELECT = "select[name='tipoCatasto']"


async def _wait_for_search_form(page, menu_link: str) -> None:
    """After a menu-link click has loaded its page: return when the search form is there, without waiting for one that is not.

    Seen on 2026-11-07 (4 of 9 full-path starts): after "Applica" the portal answers the menu link with SceltaServizio again.
    ``_click_nav`` has already returned, so that page is final: waiting ``ACTION_TIMEOUT_MS`` (15 s) for the form could only
    time out, and the row then repeated everything from a fresh SceltaServizio (+20-60 s). The bounce is recognised at once
    (province menu on SceltaServizio, no form) and the link is pressed one more time; if that does not open the form either,
    the caller's second attempt from a fresh SceltaServizio runs as before.
    """
    form = page.locator(_SEARCH_FORM_SELECT).first
    if await page.locator(_SEARCH_FORM_SELECT).count() == 0:
        bounced = "SceltaServizio.do" in page.url and await page.locator("select[name='listacom'] option").count() > 1
        if bounced:
            log.info("Menu '%s' riportato a Scelta Servizio: nuovo clic subito, senza attendere il modulo", menu_link)
            await _click_nav(page, page.get_by_role("link", name=menu_link), ACTION_TIMEOUT_MS)
    await form.wait_for(state="attached", timeout=ACTION_TIMEOUT_MS)


async def _open_search_form(page, page_logger, office, menu_link: str) -> None:
    """Open the search form of a left-menu service (``Persona fisica``, ``Persona giuridica``).

    When the wanted office is already applied and the tab is on a live SISTER page, the menu link is clicked right where
    the previous query ended: one page load. Otherwise (first query, other office, expired or reloaded session, form not
    shown) it starts from the beginning: SceltaServizio → Cambia Ufficio → menu link.
    """
    await _cache_static_assets(page)
    page.set_default_timeout(
        ACTION_TIMEOUT_MS
    )  # a form that has not answered in this time will not: fail and retry the row later
    wanted = (office or "NAZIONALE").strip().upper()
    link = page.get_by_role("link", name=menu_link)
    if _OFFICE_APPLIED.get(page) == wanted and _on_live_sister_page(page.url) and await link.count() > 0:
        try:
            await link.first.click()
            # Wait for the form itself. A load-state wait returns at once on the page that is being left (the click only starts
            # the navigation), and counting the select right then found none: the full path was started on top of the
            # navigation still in flight and the tab ended on SceltaServizio (about one search in six, 2026-10-26).
            await page.locator("select[name='tipoCatasto']").first.wait_for(state="attached", timeout=ACTION_TIMEOUT_MS)
            await _settle(page, 30000)
            await page_logger.log(page, menu_link.lower().replace(" ", "_"))
            log.debug("Modulo '%s' aperto dal menu (ufficio %s gia' applicato)", menu_link, wanted)
            return
        except Exception as exc:
            log.debug("Menu '%s' non utilizzabile (%s): riparto da Scelta Servizio", menu_link, exc)
        _OFFICE_APPLIED.pop(page, None)
    # already on SceltaServizio (the session check lands there): apply the office without loading the page a second time
    on_scelta = "SceltaServizio.do" in page.url and await page.locator("select[name='listacom'] option").count() > 1
    for attempt in (1, 2):
        try:
            await _set_office(page, page_logger, office, navigate=not on_scelta)
            await _click_nav(page, page.get_by_role("link", name=menu_link), ACTION_TIMEOUT_MS)
            await _wait_for_search_form(page, menu_link)
            break
        except Exception as exc:
            # Seen on 1 search in 3 on 2026-10-26: after "Applica" the portal answers with SceltaServizio again and the menu link
            # never opens the form. The same steps repeated from a fresh SceltaServizio work, so one more try is made here (about
            # 15 s) instead of failing the row and redoing the whole search later.
            if attempt == 2:
                raise
            log.warning(
                "Modulo '%s' non aperto (%s): secondo tentativo da Scelta Servizio",
                menu_link,
                str(exc).split("\n")[0][:120],
            )
            _OFFICE_APPLIED.pop(page, None)
            on_scelta = False
    await _settle(page, 30000)
    await page_logger.log(page, menu_link.lower().replace(" ", "_"))


async def _navigate_select_province_and_click(page, page_logger, provincia, menu_link_name):
    """Shared helper: navigate to SceltaServizio, select province, click a menu link."""
    await _set_office(page, page_logger, provincia)

    await page.get_by_role("link", name=menu_link_name, exact=True).click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, menu_link_name.lower().replace(" ", "_"))


_FORM_CONTEXT: contextvars.ContextVar = contextvars.ContextVar("sister_form_context", default=None)

_TRUE_VALUES = {"1", "true", "yes", "si", "sì", "on", "t", "y"}


@contextlib.contextmanager
def form_context(query: str, form_fields: dict | None):
    """Make the form inputs of a request visible to the form filler while its ``run_*`` function runs."""
    token = _FORM_CONTEXT.set((query, dict(form_fields or {})))
    try:
        yield
    finally:
        _FORM_CONTEXT.reset(token)


def current_form_fields() -> dict:
    ctx = _FORM_CONTEXT.get()
    return ctx[1] if ctx else {}


async def _set_control(page, fld, value) -> None:
    """Set one input of the SISTER form from its parameter value (text, date, select, radio or checkbox).

    An input that is not on the form is ignored; one that is there but hidden or disabled (e.g. a
    restriction that only exists for a province office) raises, instead of waiting for it to become usable.
    """
    base = None
    for name in fld.portal_names:
        candidate = f"[name='{name}']"
        if await page.locator(f"input{candidate}, select{candidate}, textarea{candidate}").count() > 0:
            base = candidate
            break
    if base is None:
        log.debug("Campo %s (%s) assente nel modulo: ignorato", fld.portal_names, fld.param)
        return
    text = str(value).strip()
    unavailable = Exception(f"Campo '{fld.param}' non disponibile in questo modulo (nascosto o disabilitato)")
    if fld.kind == "radio":
        raw = fld.choices.get(text.lower(), text)
        radio = page.locator(f"input[type='radio']{base}[value='{raw}']")
        if await radio.count() == 0:
            raise Exception(f"Valore '{value}' non valido per '{fld.param}' (valori: {', '.join(fld.choices) or raw})")
        if not await radio.first.is_enabled():
            raise unavailable
        await radio.first.check()
    elif fld.kind == "checkbox":
        box = page.locator(f"input[type='checkbox']{base}, input[type='radio']{base}").first
        if not (await box.is_visible() and await box.is_enabled()):
            raise unavailable
        if text.lower() in _TRUE_VALUES:
            await box.check()
        elif await box.get_attribute("type") == "checkbox":
            await box.uncheck()
    elif fld.kind == "select":
        select = page.locator(f"select{base}").first
        if not (await select.is_visible() and await select.is_enabled()):
            raise unavailable
        raw = fld.choices.get(text.lower())
        if raw is None:
            raw = await find_best_option_match(page, f"select{base}", text)
        if raw is None or await select.locator(f"option[value='{raw}']").count() == 0:
            raise Exception(f"Valore '{value}' non disponibile per '{fld.param}' in questo modulo")
        await select.select_option(raw)
        # dependent dropdowns (e.g. comune di nascita after the provincia) are loaded by the page
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=5000)
    else:
        usable = []
        for field_ in await page.locator(f"input{base}, textarea{base}").all():
            if await field_.is_visible() and await field_.is_enabled():
                usable.append(field_)
        if not usable:
            raise unavailable
        for field_ in usable:
            await field_.fill(text)


async def _apply_form_fields(page, page_no: int = 1) -> None:
    """Fill every input of the current query form that the request gave a value for (see query_forms).

    An input that only exists in one mode of a radio (``FormField.requires``) first switches the form to that
    mode, unless the request chose the other one, which is a conflict.
    """
    ctx = _FORM_CONTEXT.get()
    if not ctx:
        return
    query, values = ctx
    form = get_query_form(query)
    if form is None:
        return
    by_param = {fld.param: fld for fld in form.fields}
    chosen: dict[str, str] = {}  # mode parameter -> mode value switched to by this call
    # the inputs that exist in every mode first (a mode switch can hide some of them), then the mode-specific ones
    mode_params = {f.requires[0] for f in form.fields if f.requires}
    ordered = sorted(form.fields, key=lambda f: f.requires is not None or f.param in mode_params)
    for fld in ordered:
        value = values.get(fld.param)
        if fld.handled or fld.page != page_no or value is None or value == "":
            continue
        if fld.requires:
            mode_param, mode_value = fld.requires
            given = str(values.get(mode_param) or "").strip().lower()
            if given and given != mode_value:
                raise Exception(f"'{fld.param}' richiede {mode_param}={mode_value} (indicato: {given})")
            if not given and chosen.get(mode_param) != mode_value:
                await _set_control(page, by_param[mode_param], mode_value)
                chosen[mode_param] = mode_value
        await _set_control(page, fld, value)


_TIPO_RICHIESTA_VALUES = {"attualita": "A", "attualità": "A", "a": "A", "storica": "S", "s": "S"}


async def _select_tipo_richiesta(page, value=None) -> None:
    """Choose "Tipo richiesta" (Attualità / Storica) of a subject search form.

    ``value`` comes from the request (``tipo_richiesta`` form field). Without one the portal's own default (Attualità) stays.
    A value the form cannot take raises: answering with Attualità when Storica was asked for would be a wrong result.
    """
    value = value if value not in (None, "") else current_form_fields().get("tipo_richiesta")
    if value in (None, ""):
        return
    raw = _TIPO_RICHIESTA_VALUES.get(str(value).strip().lower())
    if raw is None:
        raise Exception(f"Tipo richiesta '{value}' non valido (attualita | storica)")
    radio = page.locator(f"input[type='radio'][name='tipo_richiesta'][value='{raw}']")
    if await radio.count() == 0:
        raise Exception(
            f"Tipo richiesta '{value}' non disponibile in questo modulo (nessun controllo 'Tipo richiesta')"
        )
    await radio.first.check()
    log.info("Tipo richiesta: [cyan]%s[/cyan]", "Storica" if raw == "S" else "Attualità")


async def _fill_richiedente_motivo(page, motivo="Esplorazione", per_conto_di=None, sezione_urbana=None):
    """Fill the richiedente, motivo, and sezione urbana fields if present."""
    import os

    if per_conto_di is None:
        per_conto_di = os.getenv("ADE_USERNAME", "")

    if per_conto_di:
        field = page.locator("input[name='richiedente']")
        if await field.count() > 0:
            await field.fill(per_conto_di)
    if motivo:
        field = page.locator("input[name='motivoText']")
        if await field.count() == 0:
            field = page.locator("input[name='motivo']")
        if await field.count() > 0:
            await field.fill(motivo)
    if sezione_urbana:
        field = page.locator("input[name='sezUrb']")
        if await field.count() > 0:
            await field.fill(str(sezione_urbana).upper())

    await _apply_form_fields(page)


_FORM_ERROR_RE = re.compile(r"((?:Il campo|La sezione)[^.]{0,80}obbligatori[oa][^.]{0,60}\.)")


async def _raise_on_form_error(page) -> None:
    """Fail loudly when SISTER bounced the form back with a validation message (e.g. "Il campo Foglio è
    obbligatorio."), instead of reporting an empty successful result."""
    match = _FORM_ERROR_RE.search(re.sub(r"\s+", " ", await page.inner_text("body")))
    if match:
        raise Exception(f"SISTER ha rifiutato il modulo: {match.group(1).strip()}")


async def _raise_if_still_on_search_form(page) -> None:
    """Fail loudly when a property search left the browser on its own search form instead of an immobili list.

    SISTER bounces a search it cannot run back to the form (a missing sezione urbana, a comune with several catasto
    codes, a bad value) with or without a message. The portal's message is reported when there is one; the error is
    not SISTER's "nessuna corrispondenza", so it is not final and the row can be repeated.
    """
    has_list = await page.locator(
        "input[type='radio'][property='visImmSel'], input[type='radio'][name='visImmSel'], input[name='confAssSub']"
    ).count()
    on_form = (
        await page.locator("input[name='particella1']").count() and await page.locator("input[name='foglio']").count()
    )
    if has_list or not on_form:
        return
    await _raise_on_form_error(page)
    text = re.sub(r"\s+", " ", await page.inner_text("body"))
    text = text.split("Dati della ricerca")[-1].strip()[:300]
    raise Exception(f"Ricerca immobile senza risultato: il portale mostra ancora il modulo di ricerca ({text})")


def _search_button(page):
    """The submit button of a SISTER search form (the label differs between the web apps)."""
    return page.locator(
        "input[name='ricerca'][value='Ricerca'], input[type='submit'][value='Ricerca'], "
        "input[name='scelta'][value='Ricerca'], "
        # Elaborato planimetrico (VisureNew app) submits with "Inoltra", not "Ricerca"
        "input[type='submit'][name='submit'][value='Inoltra']"
    ).first


async def _expand_indirizzi(page, page_logger) -> list[dict]:
    """Second page of the address search: pick each address found and list its properties."""
    rows: list[dict] = []
    total = await page.locator("select[name='indirizzoSel'] option").count()
    wanted = str(current_form_fields().get("indirizzo_selezionato") or "").strip().upper()
    for i in range(total):
        select = page.locator("select[name='indirizzoSel']")
        if await select.count() == 0:
            break
        option = select.locator("option").nth(i)
        value = await option.get_attribute("value")
        label = (await option.inner_text()).strip()
        if wanted and wanted not in label.upper():
            continue
        await select.select_option(value)
        await _apply_form_fields(page, page_no=2)
        await _search_button(page).click()
        await page.wait_for_load_state("networkidle", timeout=60000)
        await _raise_on_form_error(page)
        await page_logger.log(page, f"indirizzo_{i + 1}")
        for row in _extract_result_tables(await page.content()):
            rows.append({**row, "indirizzo_trovato": label})
        if i + 1 < total:
            await page.go_back()
            await page.wait_for_load_state("networkidle", timeout=60000)
    return rows


async def _submit_and_extract(page, page_logger, step_name):
    """Submit a SISTER search form and extract results table."""
    await page_logger.log(page, f"form_compilato_{step_name}")
    await _search_button(page).click()
    await page.wait_for_load_state("networkidle", timeout=60000)
    await _raise_on_form_error(page)
    await _wait_for_captcha(page)
    await page_logger.log(page, f"risultati_{step_name}")

    page_text = await page.inner_text("body")
    if "NESSUNA CORRISPONDENZA TROVATA" in page_text or "nessun elaborato trovato" in page_text.lower():
        return None

    return _extract_result_tables(await page.content())


# ---------------------------------------------------------------------------
# Additional SISTER search types
# ---------------------------------------------------------------------------


async def run_ricerca_indirizzo(
    page,
    provincia,
    comune,
    indirizzo,
    tipo_catasto="T",
    sezione=None,
):
    """Search by address (IND) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("indirizzo")
    log.info("[bold]Ricerca indirizzo[/bold] %s/%s '%s'", provincia, comune, indirizzo)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Indirizzo")

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)
    if not comune_value:
        raise Exception(f"Comune '{comune}' non trovato")
    await page.locator(await _comune_selector(page)).select_option(comune_value)

    await _select_sezione(page, comune, sezione)

    ind_field = page.locator("input[name='indirizzo']")
    if await ind_field.count() == 0:
        ind_field = page.locator("input[name='via']")
    if await ind_field.count() > 0:
        await ind_field.fill(indirizzo)

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "indirizzo")
    if not results and await page.locator("select[name='indirizzoSel']").count() > 0:
        results = await _expand_indirizzi(page, page_logger)
    elapsed = time.time() - time0
    immobili = results or []
    log.info("[green]Ricerca indirizzo completata[/green] in %.1fs — %d risultati", elapsed, len(immobili))

    return {
        "provincia": provincia,
        "comune": comune,
        "indirizzo": indirizzo,
        "immobili": immobili,
        "total_results": len(immobili),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_ricerca_partita(
    page,
    provincia,
    comune,
    partita,
    tipo_catasto="T",
    sezione=None,
):
    """Search by partita catastale (PART) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("partita")
    log.info("[bold]Ricerca partita[/bold] %s/%s P.%s", provincia, comune, partita)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Partita")

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)
    if not comune_value:
        raise Exception(f"Comune '{comune}' non trovato")
    await page.locator(await _comune_selector(page)).select_option(comune_value)

    partita_field = page.locator("input[name='partita'], input[name='numPart'], input[name='numPartita']").first
    await partita_field.fill(str(partita))

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "partita")
    elapsed = time.time() - time0
    immobili = results or []
    log.info("[green]Ricerca partita completata[/green] in %.1fs — %d risultati", elapsed, len(immobili))

    return {
        "provincia": provincia,
        "comune": comune,
        "partita": partita,
        "immobili": immobili,
        "total_results": len(immobili),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_ricerca_nota(
    page,
    provincia,
    numero_nota,
    anno_nota=None,
    tipo_catasto="T",
):
    """Search by annotation/note reference (NOTA) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("nota")
    log.info("[bold]Ricerca nota[/bold] %s nota=%s anno=%s", provincia, numero_nota, anno_nota)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Nota")

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    nota_field = page.locator("input[name='numNota']")
    if await nota_field.count() == 0:
        nota_field = page.locator("input[name='nota']")
    if await nota_field.count() == 0:
        nota_field = page.locator("input[name='numero']")
    await nota_field.fill(str(numero_nota))

    if anno_nota:
        anno_field = page.locator("input[name='annoNota']")
        if await anno_field.count() == 0:
            anno_field = page.locator("input[name='anno']")
        if await anno_field.count() > 0:
            await anno_field.fill(str(anno_nota))

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "nota")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Ricerca nota completata[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "numero_nota": numero_nota,
        "anno_nota": anno_nota,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_ricerca_mappa(
    page,
    provincia,
    comune,
    foglio,
    tipo_catasto="T",
    sezione=None,
    particella=None,
):
    """View/extract cadastral map data (EM) on SISTER.

    Form: EstrattoMappaForm with comuneCat, foglio, particelle fields.
    """
    time0 = time.time()
    page_logger = PageLogger("mappa")
    log.info("[bold]Ricerca mappa[/bold] %s/%s F.%s", provincia, comune, foglio)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Mappa")

    # Mappa uses comuneCat (not denomComune)
    comune_selector = "select[name='comuneCat']"
    if await page.locator(comune_selector).count() == 0:
        comune_selector = "select[name='denomComune']"
    comune_value = await find_best_option_match(page, comune_selector, comune)
    if comune_value:
        await page.locator(comune_selector).select_option(comune_value)

    # Fill foglio
    foglio_field = page.locator("input[name='foglio']")
    if await foglio_field.count() > 0:
        await foglio_field.fill(str(foglio))

    # Fill particelle (optional)
    if particella:
        part_field = page.locator("input[name='particelle']")
        if await part_field.count() > 0:
            await part_field.fill(str(particella))

    # Sezione
    await _select_sezione(page, comune, sezione)

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "mappa")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Ricerca mappa completata[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "foglio": foglio,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_export_mappa(
    page,
    provincia,
    comune,
    foglio,
    tipo_catasto="T",
    sezione=None,
):
    """Export cadastral map data (EXPM) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("export_mappa")
    log.info("[bold]Export mappa[/bold] %s/%s F.%s", provincia, comune, foglio)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Export Mappa")

    # Export Mappa uses comuneCat
    comune_selector = "select[name='comuneCat']"
    if await page.locator(comune_selector).count() == 0:
        comune_selector = "select[name='denomComune']"
    comune_value = await find_best_option_match(page, comune_selector, comune)
    if comune_value:
        await page.locator(comune_selector).select_option(comune_value)

    foglio_field = page.locator("input[name='foglio']")
    if await foglio_field.count() > 0:
        await foglio_field.fill(str(foglio))

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "export_mappa")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Export mappa completata[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "foglio": foglio,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_originali_impianto(
    page,
    provincia,
    comune,
    tipo_catasto="T",
    foglio=None,
):
    """Retrieve original registration records (OOII) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("originali_impianto")
    log.info("[bold]Originali di impianto[/bold] %s/%s", provincia, comune)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Originali di impianto")

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)
    if comune_value:
        await page.locator(await _comune_selector(page)).select_option(comune_value)

    if foglio:
        foglio_field = page.locator("input[name='foglio']")
        if await foglio_field.count() > 0:
            await foglio_field.fill(str(foglio))

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "originali_impianto")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Originali impianto completati[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_punti_fiduciali(
    page,
    provincia,
    comune,
    tipo_catasto="T",
    foglio=None,
):
    """Retrieve survey reference points (FID) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("punti_fiduciali")
    log.info("[bold]Punti fiduciali[/bold] %s/%s", provincia, comune)

    await _navigate_select_province_and_click(page, page_logger, provincia, "Punti fiduciali")

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)
    if comune_value:
        await page.locator(await _comune_selector(page)).select_option(comune_value)

    if foglio:
        foglio_field = page.locator("input[name='foglio']")
        if await foglio_field.count() > 0:
            await foglio_field.fill(str(foglio))

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "punti_fiduciali")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Punti fiduciali completati[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def _navigate_to_ispezioni(page, page_logger, provincia, cartacee=False):
    """Navigate from Visure to the Ispezioni module.

    Ispezioni is a separate SISTER module at /Ispezioni/ — clicking
    "Passa a Ispezioni" lands on a Conferma Lettura page that must be
    acknowledged before the search forms appear.
    """
    # First navigate to Visure and select province
    await _navigate_select_province_and_click(
        page, page_logger, provincia, "Passa a Ispezioni Cartacee" if cartacee else "Passa a Ispezioni"
    )

    # Click "Conferma Lettura" to enter the Ispezioni module
    conferma = page.get_by_role("link", name="Conferma Lettura")
    if await conferma.count() > 0:
        await conferma.click()
        await page.wait_for_load_state("networkidle", timeout=30000)
        await page_logger.log(page, "ispezioni_conferma")
        log.info("Conferma Lettura accettata")

    # After Conferma, we should be in /Ispezioni/SceltaServizio
    # Select the province again in the Ispezioni module
    prov_select = page.locator("select[name='listacom']")
    if await prov_select.count() > 0:
        provincia_value = await find_best_option_match(page, "select[name='listacom']", provincia)
        if provincia_value:
            await prov_select.select_option(provincia_value)
            applica = page.locator("input[type='submit'][value='Applica']")
            if await applica.count() > 0:
                await applica.click()
                await page.wait_for_load_state("networkidle", timeout=30000)
                await page_logger.log(page, "ispezioni_provincia")

    # Click "Immobile" in the Ispezioni menu (default search type)
    imm_link = page.get_by_role("link", name="Immobile")
    if await imm_link.count() > 0:
        await imm_link.click()
        await page.wait_for_load_state("networkidle", timeout=30000)
        await page_logger.log(page, "ispezioni_immobile")


async def run_ispezioni(
    page,
    provincia,
    comune,
    tipo_catasto="T",
    foglio=None,
    particella=None,
    tipo_ricerca="PF",
):
    """Search property inspection records (ISP) on SISTER.

    Navigates through the /Ispezioni/ module (separate from /Visure/).
    """
    time0 = time.time()
    page_logger = PageLogger("ispezioni")
    log.info("[bold]Ispezioni[/bold] %s/%s", provincia, comune)

    await _navigate_to_ispezioni(page, page_logger, provincia, cartacee=False)

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    # Select comune (Ispezioni may use comuneCat or denomComune)
    for sel in ["select[name='comuneCat']", "select[name='denomComune']"]:
        if await page.locator(sel).count() > 0:
            cv = await find_best_option_match(page, sel, comune)
            if cv:
                await page.locator(sel).select_option(cv)
            break

    if foglio:
        f = page.locator("input[name='foglio']")
        if await f.count() > 0:
            await f.fill(str(foglio))
    if particella:
        for pn in ["input[name='particella1']", "input[name='particella']"]:
            p = page.locator(pn)
            if await p.count() > 0:
                await p.fill(str(particella))
                break

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "ispezioni")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Ispezioni completate[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_ispezioni_cartacee(
    page,
    provincia,
    comune,
    tipo_catasto="T",
    foglio=None,
    particella=None,
):
    """Search paper inspection records (ISPCART) on SISTER."""
    time0 = time.time()
    page_logger = PageLogger("ispezioni_cartacee")
    log.info("[bold]Ispezioni cartacee[/bold] %s/%s", provincia, comune)

    await _navigate_to_ispezioni(page, page_logger, provincia, cartacee=True)

    try:
        await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
    except Exception:
        pass

    for sel in ["select[name='comuneCat']", "select[name='denomComune']"]:
        if await page.locator(sel).count() > 0:
            cv = await find_best_option_match(page, sel, comune)
            if cv:
                await page.locator(sel).select_option(cv)
            break

    if foglio:
        f = page.locator("input[name='foglio']")
        if await f.count() > 0:
            await f.fill(str(foglio))
    if particella:
        for pn in ["input[name='particella1']", "input[name='particella']"]:
            p = page.locator(pn)
            if await p.count() > 0:
                await p.fill(str(particella))
                break

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "ispezioni_cartacee")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Ispezioni cartacee completate[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_elaborato_planimetrico(
    page,
    provincia,
    comune,
    tipo_catasto="F",
    foglio=None,
    particella=None,
):
    """Retrieve Elaborato Planimetrico (ELPL) on SISTER.

    Uses a different web app at /VisureNew/SwitchWebApp.do.
    """
    time0 = time.time()
    page_logger = PageLogger("elaborato_planimetrico")
    log.info("[bold]Elaborato Planimetrico[/bold] %s/%s", provincia, comune)

    # Navigate to Visure and select province first
    await _navigate_select_province_and_click(page, page_logger, provincia, "Elaborato Planimetrico")

    # This may land on a different app (/VisureNew/)
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "elaborato_planimetrico_form")

    # Try to fill the form fields
    for sel in ["select[name='comuneCat']", "select[name='denomComune']"]:
        if await page.locator(sel).count() > 0:
            cv = await find_best_option_match(page, sel, comune)
            if cv:
                await page.locator(sel).select_option(cv)
            break

    if foglio:
        f = page.locator("input[name='foglio']")
        if await f.count() > 0:
            await f.fill(str(foglio))

    if particella:
        # the portal requires the parcel (particella1 = number, particella2 = optional suffix)
        number, _, suffix = str(particella).partition("/")
        p1 = page.locator("input[name='particella1']")
        if await p1.count() > 0:
            await p1.fill(number)
            if suffix:
                await page.locator("input[name='particella2']").fill(suffix)

    await _fill_richiedente_motivo(page)

    results = await _submit_and_extract(page, page_logger, "elaborato_planimetrico")
    elapsed = time.time() - time0
    rows = results or []
    log.info("[green]Elaborato planimetrico completato[/green] in %.1fs — %d risultati", elapsed, len(rows))

    return {
        "provincia": provincia,
        "comune": comune,
        "risultati": rows,
        "total_results": len(rows),
        **({"error": "NESSUNA CORRISPONDENZA TROVATA"} if results is None else {}),
    }


async def run_riepilogo_visure(page):
    """Retrieve Riepilogo Visure (user's query history on SISTER)."""
    time0 = time.time()
    page_logger = PageLogger("riepilogo_visure")
    log.info("[bold]Riepilogo Visure[/bold]")

    # Navigate to SceltaServizio first to ensure session
    await _navigate_to_scelta_servizio(page, page_logger)

    # Navigate to Riepilogo
    await page.goto(
        "https://sister3.agenziaentrate.gov.it/Visure/RiepilogoVisure/UtentiRiepilogoVisure.do", timeout=30000
    )
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "riepilogo_visure")

    # The page only shows a search form: fill it (data visura defaults to today) and press "Visualizza"
    await _apply_form_fields(page)
    await page.locator("input[type='submit'][name='submit'][value='Visualizza']").click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "riepilogo_risultati")

    # Extract the summary table
    results = _extract_result_tables(await page.content())
    elapsed = time.time() - time0
    log.info("[green]Riepilogo visure completato[/green] in %.1fs — %d risultati", elapsed, len(results))

    return {
        "risultati": results,
        "total_results": len(results),
        "page_visits": page_logger.page_visits,
    }


async def run_consultazione_richieste(page):
    """Retrieve pending/completed requests from SISTER's Richieste service."""
    time0 = time.time()
    page_logger = PageLogger("richieste")
    log.info("[bold]Consultazione Richieste[/bold]")

    # Navigate to SceltaServizio first
    await _navigate_to_scelta_servizio(page, page_logger)

    # Get the Richieste link URL from the page (it contains the convention number)
    richieste_link = page.locator("a:has-text('Richieste')")
    if await richieste_link.count() > 0:
        href = await richieste_link.get_attribute("href")
        if href:
            if not href.startswith("http"):
                href = "https://sister3.agenziaentrate.gov.it" + href
            await page.goto(href, timeout=30000)
            await page.wait_for_load_state("networkidle", timeout=30000)
            await page_logger.log(page, "richieste")

    # The Richieste table has its own schema and isn't a cadastral result table.
    # Return only rows with a Salva link, which means the document is ready to
    # download. Keep the request id, but don't persist the session-bound URL.
    requests = _parse_richieste_table(await page.content())
    results = [{key: value for key, value in item.items() if key != "salva_href"} for item in requests]
    elapsed = time.time() - time0
    log.info(
        "[green]Consultazione richieste completata[/green] in %.1fs — %d pronti da scaricare", elapsed, len(results)
    )

    return {
        "richieste": results,
        "risultati": results,
        "total_results": len(results),
        "page_visits": page_logger.page_visits,
    }


# ---------------------------------------------------------------------------
# Ispezioni Ipotecarie (paid service)
# ---------------------------------------------------------------------------

ISPEZIONI_IPOTECARIE_URL = "https://sister3.agenziaentrate.gov.it/Ispezioni/SceltaServizio.do?tipo=/T/TM/VIVI_"


async def _navigate_to_ispezioni_ipotecarie(page, page_logger, provincia, menu_link_name="Immobile"):
    """Navigate to the Ispezioni Ipotecarie module and select a search type.

    This handles:
    1. Navigate via "Passa a Ispezioni" from Visure
    2. Accept "Conferma Lettura"
    3. Select province
    4. Click the appropriate menu link (Persona fisica, Persona giuridica, Immobile, Nota)
    """
    await _navigate_to_ispezioni(page, page_logger, provincia, cartacee=False)

    # After province is set, click the specific search type link
    if menu_link_name != "Immobile":
        link = page.get_by_role("link", name=menu_link_name, exact=True)
        if await link.count() > 0:
            await link.click()
            await page.wait_for_load_state("networkidle", timeout=30000)
            await page_logger.log(page, f"ispezioni_{menu_link_name.lower().replace(' ', '_')}")


async def _extract_cost_from_page(page):
    """Extract the cost/price from a SISTER confirmation page.

    Returns (cost_text, cost_value) or (None, None) if no cost found.
    """
    page_text = await page.inner_text("body")

    # Look for cost patterns: "Costo: € X,XX" or "Importo: X,XX" or "EUR X.XX"
    import re

    patterns = [
        r"[Cc]osto[:\s]+[€EUR\s]*([\d.,]+)",
        r"[Ii]mporto[:\s]+[€EUR\s]*([\d.,]+)",
        r"[Pp]rezzo[:\s]+[€EUR\s]*([\d.,]+)",
        r"€\s*([\d.,]+)",
        r"EUR\s*([\d.,]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, page_text)
        if match:
            cost_text = match.group(0).strip()
            cost_val = match.group(1).replace(".", "").replace(",", ".")
            try:
                return cost_text, float(cost_val)
            except ValueError:
                return cost_text, 0.0

    return None, None


async def _handle_cost_confirmation(page, page_logger, auto_confirm=False):
    """Handle the cost confirmation page in Ispezioni Ipotecarie.

    Returns:
        dict with keys: confirmed (bool), cost_text, cost_value, error
    """
    await page_logger.log(page, "cost_confirmation")

    cost_text, cost_value = await _extract_cost_from_page(page)

    if cost_text:
        log.info("Costo rilevato: [yellow]%s[/yellow] (€%.2f)", cost_text, cost_value or 0)

    # Check if there's a confirmation button
    conferma_btn = page.locator("input[value='Conferma']")
    if await conferma_btn.count() == 0:
        conferma_btn = page.locator("button:has-text('Conferma')")
    if await conferma_btn.count() == 0:
        conferma_btn = page.locator("input[type='submit'][value*='onferma']")

    if await conferma_btn.count() == 0:
        # No confirmation page — might be a free query or already confirmed
        return {"confirmed": True, "cost_text": cost_text, "cost_value": cost_value}

    if not auto_confirm:
        log.warning("Conferma costo richiesta: %s — usa --yes per auto-approvare", cost_text or "importo sconosciuto")
        return {
            "confirmed": False,
            "cost_text": cost_text,
            "cost_value": cost_value,
            "error": f"Cost confirmation required: {cost_text or 'unknown amount'}. Use --yes to auto-approve.",
        }

    # Auto-confirm
    log.info("Auto-conferma costo: %s", cost_text)
    await conferma_btn.first.click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "cost_confirmed")

    return {"confirmed": True, "cost_text": cost_text, "cost_value": cost_value}


async def run_ispezione_ipotecaria(
    page,
    provincia,
    comune=None,
    tipo_ricerca="immobile",
    codice_fiscale=None,
    identificativo=None,
    foglio=None,
    particella=None,
    numero_nota=None,
    anno_nota=None,
    tipo_catasto="T",
    auto_confirm=False,
):
    """Execute an Ispezione Ipotecaria (paid inspection) on SISTER.

    tipo_ricerca: 'immobile', 'persona_fisica', 'persona_giuridica', 'nota'
    auto_confirm: if True, automatically confirm cost without prompting
    """
    import os

    time0 = time.time()
    page_logger = PageLogger("ispezione_ipotecaria")

    menu_map = {
        "immobile": "Immobile",
        "persona_fisica": "Persona fisica",
        "persona_giuridica": "Persona giuridica",
        "nota": "Nota",
    }
    menu_link = menu_map.get(tipo_ricerca, "Immobile")
    log.info("[bold]Ispezione Ipotecaria[/bold] tipo=%s %s/%s", tipo_ricerca, provincia, comune or "")

    # Navigate to Ispezioni and select the search type
    await _navigate_to_ispezioni_ipotecarie(page, page_logger, provincia, menu_link)

    # Fill search form based on tipo_ricerca
    if tipo_ricerca == "immobile":
        try:
            await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
        except Exception:
            pass

        for sel in ["select[name='comuneCat']", "select[name='denomComune']"]:
            if await page.locator(sel).count() > 0:
                cv = await find_best_option_match(page, sel, comune or "")
                if cv:
                    await page.locator(sel).select_option(cv)
                break

        if foglio:
            f = page.locator("input[name='foglio']")
            if await f.count() > 0:
                await f.fill(str(foglio))
        if particella:
            for pn in ["input[name='particella1']", "input[name='particella']"]:
                p = page.locator(pn)
                if await p.count() > 0:
                    await p.fill(str(particella))
                    break

    elif tipo_ricerca == "persona_fisica":
        if codice_fiscale:
            # Try CF radio + field
            cf_radio = page.locator("input[name='selDatiAna'][value='CF']")
            if await cf_radio.count() > 0:
                await cf_radio.click()
            cf_field = page.locator("input[name='cod_fisc_pf']")
            if await cf_field.count() == 0:
                cf_field = page.locator("input[name='codFiscale']")
            if await cf_field.count() > 0:
                await cf_field.fill(codice_fiscale.upper())

    elif tipo_ricerca == "persona_giuridica":
        if identificativo:
            cf_radio = page.locator("input[name='selCfDn'][value='CF_PNF']")
            if await cf_radio.count() > 0:
                await cf_radio.click()
            cf_field = page.locator("input[name='cod_fisc']")
            if await cf_field.count() == 0:
                cf_field = page.locator("input[name='codFiscale']")
            if await cf_field.count() > 0:
                await cf_field.fill(identificativo.upper())

    elif tipo_ricerca == "nota":
        if numero_nota:
            nota_field = page.locator("input[name='numNota']")
            if await nota_field.count() == 0:
                nota_field = page.locator("input[name='nota']")
            if await nota_field.count() > 0:
                await nota_field.fill(str(numero_nota))
        if anno_nota:
            anno_field = page.locator("input[name='annoNota']")
            if await anno_field.count() == 0:
                anno_field = page.locator("input[name='anno']")
            if await anno_field.count() > 0:
                await anno_field.fill(str(anno_nota))

    # Fill richiedente
    per_conto_di = os.getenv("ADE_USERNAME", "")
    await _fill_richiedente_motivo(page, motivo="Ispezione ipotecaria", per_conto_di=per_conto_di)
    await page_logger.log(page, "form_compilato")

    # Submit the search
    log.info("Submitting ispezione ipotecaria...")
    ricerca_btn = page.locator("input[name='ricerca'][value='Ricerca']")
    if await ricerca_btn.count() == 0:
        ricerca_btn = page.locator("input[type='submit'][value='Ricerca']")
    await ricerca_btn.click()
    await page.wait_for_load_state("networkidle", timeout=60000)
    await page_logger.log(page, "risultati_pre_conferma")

    # Check for "no results"
    page_text = await page.inner_text("body")
    if "NESSUNA CORRISPONDENZA TROVATA" in page_text:
        elapsed = time.time() - time0
        log.warning("Nessuna corrispondenza (%.1fs)", elapsed)
        return {
            "tipo_ricerca": tipo_ricerca,
            "provincia": provincia,
            "risultati": [],
            "total_results": 0,
            "cost": None,
            "error": "NESSUNA CORRISPONDENZA TROVATA",
            "page_visits": page_logger.page_visits,
        }

    # Handle cost confirmation
    cost_result = await _handle_cost_confirmation(page, page_logger, auto_confirm=auto_confirm)

    if not cost_result["confirmed"]:
        elapsed = time.time() - time0
        return {
            "tipo_ricerca": tipo_ricerca,
            "provincia": provincia,
            "risultati": [],
            "total_results": 0,
            "cost": {"text": cost_result.get("cost_text"), "value": cost_result.get("cost_value")},
            "confirmed": False,
            "error": cost_result.get("error", "Cost confirmation required"),
            "page_visits": page_logger.page_visits,
        }

    # Extract results after confirmation
    results = _extract_result_tables(await page.content())
    elapsed = time.time() - time0
    log.info(
        "[green]Ispezione ipotecaria completata[/green] in %.1fs — %d risultati, costo: %s",
        elapsed,
        len(results),
        cost_result.get("cost_text", "N/A"),
    )

    return {
        "tipo_ricerca": tipo_ricerca,
        "provincia": provincia,
        "risultati": results,
        "total_results": len(results),
        "cost": {"text": cost_result.get("cost_text"), "value": cost_result.get("cost_value")},
        "confirmed": True,
        "page_visits": page_logger.page_visits,
    }


async def run_ispezioni_ipotecarie_stato(page):
    """Check automation status (Stato dell'automazione) in Ispezioni Ipotecarie."""
    page_logger = PageLogger("ispezioni_stato")
    log.info("[bold]Stato automazione ispezioni[/bold]")

    # This is typically an info page — navigate and extract content
    await _navigate_to_scelta_servizio(page, page_logger)
    # Navigate to Ispezioni via "Passa a Ispezioni"
    await page.get_by_role("link", name="Passa a Ispezioni", exact=True).click()
    await page.wait_for_load_state("networkidle", timeout=30000)

    # Click Conferma Lettura
    conferma = page.get_by_role("link", name="Conferma Lettura")
    if await conferma.count() > 0:
        await conferma.click()
        await page.wait_for_load_state("networkidle", timeout=30000)

    # Click "Stato dell'automazione"
    stato_link = page.get_by_role("link", name="Stato dell'automazione")
    if await stato_link.count() > 0:
        await stato_link.click()
        await page.wait_for_load_state("networkidle", timeout=30000)
        await page_logger.log(page, "stato_automazione")

    results = _extract_result_tables(await page.content())
    return {"risultati": results, "total_results": len(results)}


async def run_ispezioni_ipotecarie_elenchi(page):
    """Retrieve billed/accounted lists (Elenchi contabilizzati) from Ispezioni Ipotecarie."""
    page_logger = PageLogger("ispezioni_elenchi")
    log.info("[bold]Elenchi contabilizzati[/bold]")

    await _navigate_to_scelta_servizio(page, page_logger)
    await page.get_by_role("link", name="Passa a Ispezioni", exact=True).click()
    await page.wait_for_load_state("networkidle", timeout=30000)

    conferma = page.get_by_role("link", name="Conferma Lettura")
    if await conferma.count() > 0:
        await conferma.click()
        await page.wait_for_load_state("networkidle", timeout=30000)

    elenchi_link = page.get_by_role("link", name="Elenchi contabilizzati")
    if await elenchi_link.count() > 0:
        await elenchi_link.click()
        await page.wait_for_load_state("networkidle", timeout=30000)
        await page_logger.log(page, "elenchi_contabilizzati")

    results = _extract_result_tables(await page.content())
    return {"risultati": results, "total_results": len(results)}


def _extract_riepilogo_ispezioni(page_html: str) -> list:
    """Rows of the Riepilogo Ispezioni table (the ispezioni already run).

    The page's column headers are not known to ``_extract_result_tables``'s keyword filter, so this takes the
    table with the most data rows among those that have a header row. Layout tables (no ``<th>``) are skipped.
    """
    soup = BeautifulSoup(page_html, "html.parser")
    best: list = []
    for table in soup.find_all("table"):
        if table.find("table") or not table.find("th"):
            continue  # a layout table around other tables, or one without headers
        rows = _table_rows(table)
        if len(rows) > len(best):
            best = rows
    return best


async def run_ispezioni_ipotecarie_riepilogo(page):
    """List the ispezioni ipotecarie already run (Riepilogo Ispezioni): read only, nothing is requested or charged.

    Reaches the page like the other Ispezioni Ipotecarie pages (Passa a Ispezioni, Conferma Lettura, left menu).
    The portal link is ``Ispezioni/RiepilogoIspezioni/RiepilogoIsp.do``; the columns are returned as the portal
    labels them, so the result is verified against a live session rather than assumed (CLAUDE.md: browser flow).
    """
    page_logger = PageLogger("ispezioni_riepilogo")
    log.info("[bold]Riepilogo ispezioni ipotecarie[/bold]")

    await _navigate_to_scelta_servizio(page, page_logger)
    await page.get_by_role("link", name="Passa a Ispezioni", exact=True).click()
    await page.wait_for_load_state("networkidle", timeout=30000)

    conferma = page.get_by_role("link", name="Conferma Lettura")
    if await conferma.count() > 0:
        await conferma.click()
        await page.wait_for_load_state("networkidle", timeout=30000)

    riepilogo_link = page.get_by_role("link", name="Riepilogo Ispezioni")
    if await riepilogo_link.count() == 0:
        raise RuntimeError("Voce 'Riepilogo Ispezioni' non trovata nel menu Ispezioni ipotecarie")
    await riepilogo_link.click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "riepilogo_ispezioni")

    results = _extract_riepilogo_ispezioni(await page.content())
    return {"risultati": results, "total_results": len(results)}


async def extract_all_sezioni(
    page: Page,
    tipo_catasto: str = "T",
    max_province: int = 200,
    *,
    progress_callback=None,
    completed_province_values=None,
    initial_results=None,
) -> list:
    """
    Estrae tutte le sezioni per tutte le province e comuni d'Italia.

    Args:
        page: Pagina Playwright autenticata
        tipo_catasto: 'T' per Terreni, 'F' per Fabbricati
        max_province: Numero massimo di province da processare

    Returns:
        Lista di dizionari con dati delle sezioni
    """
    sezioni_data = list(initial_results or [])
    completed_values = set(completed_province_values or ())
    page_logger = PageLogger("sezioni")

    try:
        log.info("[bold]Estrazione sezioni[/bold] tipo=%s max_province=%d", tipo_catasto, max_province)

        await _navigate_to_scelta_servizio(page, page_logger)

        # Estrai tutte le province
        provincia_options = await page.locator("select[name='listacom'] option").all()
        province_list = []

        for option in provincia_options:
            value = await option.get_attribute("value")
            text = await option.inner_text()
            if value and text and value.strip() and text.strip():
                if "NAZIONALE" not in text.upper():
                    province_list.append({"value": value.strip(), "text": text.strip()})

        total_provinces = len(province_list)
        work_list = province_list[:max_province] if max_province > 0 else province_list
        log.info("Processando %d province", len(work_list))

        for i, provincia in enumerate(work_list):
            provincia_value = provincia["value"]
            if provincia_value in completed_values:
                continue
            # A retry replaces this province's earlier partial chunk.
            sezioni_data = [row for row in sezioni_data if str(row.get("provincia_value") or "") != provincia_value]
            log.info("[bold]Provincia %d/%d[/bold]: %s", i + 1, len(work_list), provincia["text"])
            province_ok = False

            try:
                await page.locator("select[name='listacom']").select_option(provincia["value"])
                await page.locator("input[type='submit'][value='Applica']").click()
                await page.wait_for_load_state("networkidle", timeout=30000)

                await page.get_by_role("link", name="Immobile").click()
                await page.wait_for_load_state("networkidle", timeout=30000)

                try:
                    await page.locator("select[name='tipoCatasto']").select_option(tipo_catasto)
                except Exception as e:
                    log.warning("Errore selezione tipo catasto per %s: %s", provincia["text"], e)

                # Estrai tutti i comuni per questa provincia
                comune_options = await page.locator(f"{await _comune_selector(page)} option").all()
                comuni_list = []

                for option in comune_options:
                    value = await option.get_attribute("value")
                    text = await option.inner_text()
                    if value and text and value.strip() and text.strip():
                        comuni_list.append({"value": value.strip(), "text": text.strip()})

                log.info("%d comuni per %s", len(comuni_list), provincia["text"])

                for j, comune in enumerate(comuni_list):
                    log.debug("Comune %d/%d: %s", j + 1, len(comuni_list), comune["text"])

                    try:
                        await page.locator(await _comune_selector(page)).select_option(comune["value"])

                        await page.locator("input[name='selSezione'][value='scegli la sezione']").click()
                        await page.wait_for_load_state("networkidle", timeout=30000)

                        comune_sezioni_data = []

                        try:
                            sezione_options = await page.locator("select[name='sezione'] option").all()
                            available_sections = []

                            for option in sezione_options:
                                value = await option.get_attribute("value")
                                text = await option.inner_text()
                                if value and text and value.strip() and text.strip():
                                    available_sections.append({"value": value.strip(), "text": text.strip()})

                            log.debug("%d sezioni per %s", len(available_sections), comune["text"])

                            for sezione in available_sections:
                                comune_sezioni_data.append(
                                    {
                                        "provincia_nome": provincia["text"],
                                        "provincia_value": provincia["value"],
                                        "comune_nome": comune["text"],
                                        "comune_value": comune["value"],
                                        "sezione_nome": sezione["text"],
                                        "sezione_value": sezione["value"],
                                        "tipo_catasto": tipo_catasto,
                                    }
                                )

                            if len(available_sections) == 0:
                                comune_sezioni_data.append(
                                    {
                                        "provincia_nome": provincia["text"],
                                        "provincia_value": provincia["value"],
                                        "comune_nome": comune["text"],
                                        "comune_value": comune["value"],
                                        "sezione_nome": None,
                                        "sezione_value": None,
                                        "tipo_catasto": tipo_catasto,
                                    }
                                )

                        except Exception as e:
                            log.warning("Errore estrazione sezioni per %s: %s", comune["text"], e)
                            comune_sezioni_data.append(
                                {
                                    "provincia_nome": provincia["text"],
                                    "provincia_value": provincia["value"],
                                    "comune_nome": comune["text"],
                                    "comune_value": comune["value"],
                                    "sezione_nome": None,
                                    "sezione_value": None,
                                    "tipo_catasto": tipo_catasto,
                                }
                            )

                        if comune_sezioni_data:
                            sezioni_data.extend(comune_sezioni_data)

                    except Exception as e:
                        log.warning("Errore comune %s: %s", comune["text"], e)
                        continue

                log.info(
                    "Provincia %s completata — %d sezioni totali finora",
                    provincia["text"],
                    len(sezioni_data),
                )
                province_ok = True

                # Torna alla pagina principale per la prossima provincia
                await page.goto(SISTER_SCELTA_SERVIZIO_URL, timeout=60000)
                await page.wait_for_load_state("networkidle", timeout=30000)

            except Exception as e:
                log.error("Errore provincia %s: %s", provincia["text"], e)

            if province_ok:
                completed_values.add(provincia_value)
            if progress_callback is not None:
                records = [row for row in sezioni_data if str(row.get("provincia_value") or "") == provincia_value]
                should_stop = await progress_callback(
                    {
                        "province": provincia,
                        "records": records,
                        "completed": len(completed_values),
                        "total": total_provinces,
                        "completed_province_values": sorted(completed_values),
                    }
                )
                if should_stop:
                    break

        log.info("[green]Estrazione completata[/green]: %d sezioni totali", len(sezioni_data))
        return sezioni_data

    except Exception as e:
        log.error("Errore durante estrazione sezioni: %s", e)
        return sezioni_data


async def run_visura_immobile(
    page,
    provincia="Trieste",
    comune="Trieste",
    sezione=None,
    foglio="9",
    particella="166",
    subalterno=None,
    sezione_urbana=None,
):
    """
    Esegue una visura catastale per un immobile specifico (solo per fabbricati con subalterno).

    Args:
        page: Pagina Playwright autenticata
        provincia: Nome della provincia
        comune: Nome del comune
        sezione: Sezione territoriale (opzionale)
        foglio: Numero foglio
        particella: Numero particella
        subalterno: Numero subalterno (obbligatorio per questa funzione)

    Returns:
        Dict con intestati dell'immobile specificato
    """
    time0 = time.time()
    page_logger = PageLogger("visura_immobile")
    sezione_info = f", sezione={sezione}" if sezione else ""
    log.info(
        "[bold]Visura immobile[/bold] %s/%s F.%s P.%s Sub.%s%s",
        provincia,
        comune,
        foglio,
        particella,
        subalterno,
        sezione_info,
    )

    if not subalterno:
        raise ValueError("Il subalterno è obbligatorio per le visure per immobile specifico")

    # STEP 1: Selezione Ufficio Provinciale
    log.info("Navigando a SceltaServizio...")
    await _navigate_to_scelta_servizio(page, page_logger)

    # Trova e seleziona la provincia corretta
    provincia_value = await find_best_option_match(page, "select[name='listacom']", provincia)
    if not provincia_value:
        raise Exception(f"Provincia '{provincia}' non trovata")

    log.info("Provincia: [cyan]%s[/cyan]", provincia_value)
    await page.locator("select[name='listacom']").select_option(provincia_value)
    await _click_nav(page, page.locator("input[type='submit'][value='Applica']"), 30000)
    await page_logger.log(page, "provincia_applicata")

    # STEP 2: Ricerca per immobili
    log.info("Ricerca per immobile (Fabbricati)...")
    await page.get_by_role("link", name="Immobile").click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await page_logger.log(page, "immobile")

    await page.locator("select[name='tipoCatasto']").select_option("F")

    # Trova e seleziona il comune
    comune_value = await find_best_option_match(page, await _comune_selector(page), comune)
    if not comune_value:
        raise Exception(f"Comune '{comune}' non trovato")

    log.info("Comune: [cyan]%s[/cyan]", comune_value)
    await page.locator(await _comune_selector(page)).select_option(comune_value)

    await _select_sezione(page, comune, sezione)

    # Fill "Sezione urbana" — only when explicitly provided (separate from dropdown sezione)
    if sezione_urbana:
        sez_urb_field = page.locator("input[name='sezUrb']")
        if await sez_urb_field.count() > 0:
            await sez_urb_field.fill(str(sezione_urbana).upper())
            log.info("Sezione urbana: [cyan]%s[/cyan]", sezione_urbana)

    # Inserisci dati immobile
    log.info(
        "Foglio: [cyan]%s[/cyan]  Particella: [cyan]%s[/cyan]  Sub: [cyan]%s[/cyan]", foglio, particella, subalterno
    )
    await page.locator("input[name='foglio']").fill(str(foglio))
    await page.locator("input[name='particella1']").fill(str(particella))
    await page.locator("input[name='subalterno1']").fill(str(subalterno))

    await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)
    await page_logger.log(page, "form_compilato")

    # Clicca Ricerca
    log.info("Esecuzione ricerca...")
    await page.locator("input[name='scelta'][value='Ricerca']").click()
    await page.wait_for_load_state("networkidle", timeout=30000)
    await _wait_for_captcha(page)
    await page_logger.log(page, "ricerca")

    # STEP 3: Gestisci conferma assenza subalterno (se necessario)
    try:
        conferma_button = page.locator("input[name='confAssSub'][value='Conferma']")
        if await conferma_button.count() > 0:
            log.warning("Confermi Assenza Subalterno — confermando automaticamente")
            await conferma_button.click()
            await page.wait_for_load_state("networkidle", timeout=30000)
            await page_logger.log(page, "conferma_subalterno")
    except Exception as e:
        log.debug("Conferma subalterno non necessaria: %s", e)

    await page_logger.log(page, "risultati")

    # STEP 4: Estrazione dati immobile
    log.info("Estraendo dati immobile...")
    immobile_data = {}
    try:
        immobili_table = page.locator("table.listaIsp4").first
        if await immobili_table.count() > 0:
            immobili_html = await immobili_table.inner_html()
            immobili = parse_table(immobili_html)
            immobile_data = immobili[0] if immobili else {}
            log.debug("Dati immobile: %s", immobile_data)
    except Exception as e:
        log.warning("Errore estrazione dati immobile: %s", e)

    # STEP 5: Estrazione intestati
    log.info("Estraendo intestati...")
    intestati = []

    # Re-fill richiedente/motivo/sezUrb on results page (SISTER clears them after submit)
    await _fill_richiedente_motivo(page, sezione_urbana=sezione_urbana)
    try:
        intestati_button_selectors = [
            "input[name='intestati'][value='Intestati']",
            "input[value='Intestati']",
            "input[name='intestati']",
            "button:has-text('Intestati')",
            "input[type='submit'][value*='ntestat']",
            "input[type='button'][value*='ntestat']",
            "*[value='Intestati']",
            "a:has-text('Intestati')",
        ]

        intestati_button = None
        for selector in intestati_button_selectors:
            try:
                locator = page.locator(selector)
                if await locator.count() > 0:
                    intestati_button = locator.first
                    log.debug("Bottone Intestati trovato: %s", selector)
                    break
            except Exception as e:
                log.debug("Selettore Intestati '%s' fallito: %s", selector, e)
                continue

        if intestati_button:
            await intestati_button.click()
            await page.wait_for_load_state("networkidle", timeout=30000)
            await page_logger.log(page, "intestati")

            selectors = [
                "table.listaIsp4",
                "table[class*='lista']",
                "table:has(th:text('Cognome'))",
                "table:has(th:text('Nome'))",
                "table:has(th:text('Nominativo o denominazione'))",
                "table:has(th:text('Codice fiscale'))",
                "table:has(th:text('Titolarità'))",
                "table",
            ]

            for selector in selectors:
                try:
                    intestati_table = page.locator(selector)
                    count = await intestati_table.count()

                    if count > 0:
                        for i in range(count):
                            try:
                                table_elem = intestati_table.nth(i)
                                intestati_html = await table_elem.inner_html(timeout=10000)

                                if (
                                    "Cognome" in intestati_html
                                    or "Nome" in intestati_html
                                    or "Soggetto" in intestati_html
                                    or "Nominativo o denominazione" in intestati_html
                                    or "Codice fiscale" in intestati_html
                                    or "Titolarità" in intestati_html
                                ):
                                    intestati = parse_table(intestati_html)
                                    log.info("[green]%d intestati[/green] estratti", len(intestati))
                                    break
                                else:
                                    temp_intestati = parse_table(intestati_html)
                                    if temp_intestati and len(temp_intestati) > 0:
                                        if "Foglio" not in intestati_html and "Particella" not in intestati_html:
                                            intestati = temp_intestati
                                            log.info("[green]%d intestati[/green] estratti (fallback)", len(intestati))
                                            break
                            except Exception as e:
                                log.debug("Errore tabella intestati %d: %s", i, e)
                                continue

                        if intestati:
                            break

                except Exception as e:
                    log.debug("Errore selettore intestati '%s': %s", selector, e)
                    continue
        else:
            log.warning("Bottone Intestati non trovato")

            # Debug: stampa tutti gli input e button disponibili
            try:
                all_inputs = await page.locator("input").all()
                log.debug("Trovati %d elementi input", len(all_inputs))
                for idx, inp in enumerate(all_inputs):
                    try:
                        tag_name = await inp.evaluate("el => el.tagName")
                        input_type = await inp.get_attribute("type") or "text"
                        name = await inp.get_attribute("name") or ""
                        value = await inp.get_attribute("value") or ""
                        log.debug("  %d: %s type='%s' name='%s' value='%s'", idx, tag_name, input_type, name, value)
                    except Exception:
                        pass

                all_buttons = await page.locator("button").all()
                log.debug("Trovati %d elementi button", len(all_buttons))
                for idx, btn in enumerate(all_buttons):
                    try:
                        text = await btn.inner_text()
                        name = await btn.get_attribute("name") or ""
                        value = await btn.get_attribute("value") or ""
                        log.debug("  %d: text='%s' name='%s' value='%s'", idx, text, name, value)
                    except Exception:
                        pass

            except Exception as e:
                log.debug("Errore debug elementi: %s", e)
    except Exception as e:
        log.error("Errore estrazione intestati: %s", e)

    elapsed = time.time() - time0
    log.info("[green]Visura immobile completata[/green] in %.1fs — %d intestati", elapsed, len(intestati))

    result = {
        "immobile": immobile_data,
        "intestati": intestati,
        "total_intestati": len(intestati),
        "page_visits": page_logger.page_visits,
    }

    return result


# ---------------------------------------------------------------------------
# Historical property visure and subject (persona fisica) documents / property lists
# ---------------------------------------------------------------------------


async def run_visura_storica(
    page,
    provincia,
    comune,
    foglio,
    particella,
    tipo_catasto="F",
    subalterno=None,
    sezione=None,
):
    """Historical visura per immobile (Storica Analitica); skips the per-owner Visura per Soggetto step."""
    return await run_visura(
        page,
        provincia=provincia,
        comune=comune,
        sezione=sezione,
        foglio=foglio,
        particella=particella,
        tipo_catasto=tipo_catasto,
        subalterno=subalterno,
        tipo_visura="storica_analitica",
        visura_soggetto=False,
    )


_SOGGETTO_STORICA_VALUES = {"analitica": "0", "sintetica": "5"}
_PROVINCE_RADIOS = "input[type='radio'][name='omonimonazionale'], input[type='radio'][property='omonimonazionale']"
NO_MATCH_ERROR = "NESSUNA CORRISPONDENZA TROVATA"
# SISTER lists at most 400 subjects for a search: more are refused on the search form itself, asking for more parameters
TOO_MANY_MARKER = "Superato il limite massimo di 400 elementi"
TOO_MANY_ERROR = f"{TOO_MANY_MARKER}. Aggiungere altri parametri per la ricerca"


def _too_many(page_text: str) -> bool:
    """Is this SISTER's refusal of a search that matches more than 400 subjects?"""
    return TOO_MANY_MARKER in (page_text or "")


def _criteria_refinement(page_text: str) -> str | None:
    """Recognize result-size and response-time refusals before parsing an empty page as zero properties."""
    return search_refinement_error(page_text)


# why the last search of a tab found no subject (SISTER's own answer, kept to report it as it is)
_SEARCH_ERROR: "weakref.WeakKeyDictionary[Page, str]" = weakref.WeakKeyDictionary()
# the subjects the last *Elenco Omonimi* page of a tab listed (persons: cognome, nome, nascita, sesso, codice fiscale; companies:
# denominazione, sede, codice fiscale). The flow clicks through that page; this keeps what it showed
_LISTED_SUBJECTS: "weakref.WeakKeyDictionary[Page, list[dict]]" = weakref.WeakKeyDictionary()
_OMONIMO_RADIOS = "input[type='radio'][name='omonimoSelezionato'], input[type='radio'][property='omonimoSelezionato']"


def _omonimi_table_rows(page_html: str) -> list[dict]:
    """The rows of the *Elenco Omonimi* table, found by its radios (a person's table has no property-style header)."""
    soup = BeautifulSoup(page_html, "html.parser")
    for table in soup.find_all("table"):
        if table.find("input", attrs={"name": "omonimoSelezionato"}) or table.find(
            "input", attrs={"property": "omonimoSelezionato"}
        ):
            return [row for row in _table_rows(table) if isinstance(row, dict) and row.get("omonimoSelezionato")]
    return []


async def _selected_subject(page) -> dict:
    """The "Soggetto selezionato" block of the properties page (who the list belongs to), or ``{}``."""
    try:
        box = page.locator("fieldset", has_text="Soggetto selezionato")
        text = await box.first.inner_text(timeout=3000) if await box.count() else ""
        return parse_soggetto_selezionato(text)
    except Exception as e:  # noqa: BLE001 (nice to have: never fail a search for it)
        log.debug("Soggetto selezionato non letto: %s", e)
        return {}


def _match_omonimo(rows: list[dict], record: dict) -> int | None:
    """Index of the Elenco Omonimi row that is ``record`` (denominazione + sede, case and spacing ignored)."""

    def norm(value) -> str:
        return " ".join(str(value or "").split()).casefold()

    for i, row in enumerate(rows):
        if norm(row.get("Denominazione")) == norm(record.get("denominazione")) and norm(row.get("Sede")) == norm(
            record.get("sede")
        ):
            return i
    return None


def _seat_province(record: dict) -> str | None:
    """The province sigla of a record's seat (``PARMA (PR)`` -> ``PR``)."""
    found = re.search(r"\(([A-Za-z]{2})\)\s*$", str(record.get("sede") or ""))
    return found.group(1).upper() if found else None


_SEARCH_REUSED: set = set()


def _reuse_omonimi() -> bool:
    """Opt-in (SISTER_REUSE_OMONIMI=1): next record via Indietro instead of a new search; untested on the live portal."""
    return os.getenv("SISTER_REUSE_OMONIMI", "0").strip().lower() in ("1", "true", "yes", "on")


async def _back_to_omonimi(page, wanted: int) -> bool:
    """From a record's Immobili/province page press *Indietro* until the Elenco Omonimi radios show (max 3 clicks)."""
    try:
        for _ in range(3):
            count = await page.locator(_OMONIMO_RADIOS).count()
            if count > wanted:
                return True
            if count > 0:
                return False
            back = page.locator("input[type='submit'][name='indietro']")
            if await back.count() == 0:
                return False
            await _click_nav(page, back.first)
        return await page.locator(_OMONIMO_RADIOS).count() > wanted
    except Exception as exc:  # noqa: BLE001 (fall back to the full search)
        log.debug("Indietro verso Elenco Omonimi non riuscito: %s", exc)
        return False


async def _open_record_by_search(page, identifier, tipo_catasto, provincia, omonimo_index) -> bool:
    """Full path (search, pick the record, Ricerca), used when the shortcut did not land on the province table."""
    found = await _search_persona_giuridica(page, identifier, tipo_catasto=tipo_catasto, provincia=provincia)
    if found.get("error"):
        _SEARCH_ERROR[page] = found["error"]
        return False
    omonimo = page.locator(_OMONIMO_RADIOS)
    if await omonimo.count() > omonimo_index:
        await omonimo.nth(omonimo_index).check()
        await _click_nav(page, page.locator("input[name='visura'][value='Ricerca']"))
    return True


async def _open_soggetto_province_page(
    page, identifier, tipo_catasto, provincia, azienda=False, omonimo_index=0, omonimo_match=None
) -> bool:
    """Search a persona fisica (codice fiscale) or giuridica (partita IVA) and stop on the page offering
    Immobili / Visura per Soggetto.

    ``omonimo_index``: which record of the homonym page to open (0 = the first). A code can carry many registry records.

    Returns False when SISTER finds no match.
    """
    if azienda and omonimo_index > 0 and _reuse_omonimi() and await _back_to_omonimi(page, omonimo_index):
        # next registry record of the same code: the Elenco Omonimi page is shown again, no new search (~3 s saved)
        found = {}
        _SEARCH_REUSED.add(page)
    elif azienda:
        found = await _search_persona_giuridica(page, identifier, tipo_catasto=tipo_catasto, provincia=provincia)
    else:
        found = await _search_soggetto(page, identifier, tipo_catasto=tipo_catasto, provincia=provincia)
    if found.get("error"):
        _SEARCH_ERROR[page] = found["error"]
        return False
    # SceltaOmonimi rejects the submit ("Selezionare un Omonimo") unless one homonym is selected
    omonimo = page.locator(_OMONIMO_RADIOS)
    available = await omonimo.count()
    _LISTED_SUBJECTS.pop(page, None)
    if available > 0:
        if omonimo_index >= available:
            raise Exception(f"Omonimo {omonimo_index + 1} non trovato: la pagina ne elenca {available}")
        # keep everything the page says about the listed subjects before clicking through it
        rows = _omonimi_table_rows(await page.content())
        if (
            omonimo_match
        ):  # a narrower search lists the records again, possibly in another order: find ours by name and seat
            omonimo_index = _match_omonimo(rows, omonimo_match)
            if omonimo_index is None:
                raise Exception(
                    f"Record {omonimo_match.get('denominazione', '')!r} non trovato nella ricerca ristretta"
                )
        _LISTED_SUBJECTS[page] = [omonimo_details(row, i + 1, i == omonimo_index) for i, row in enumerate(rows)]
        await omonimo.nth(omonimo_index).check()
    ricerca = page.locator("input[name='visura'][value='Ricerca']")
    if await ricerca.count() == 0:
        if await page.locator("input[name='immobili'][value='Immobili']").count() > 0:
            return True  # no homonym step for this subject: the province table is already shown
        # neither page: say what is there instead of waiting 30 s for a button that never comes
        text = re.sub(r"\s+", " ", await page.inner_text("body"))
        refinement_error = _criteria_refinement(text)
        if refinement_error:
            _SEARCH_ERROR[page] = refinement_error
            return False
        if "deserialize retrieved object" in text:
            # SISTER's own server error (Error 500 / EJBException): the server-side state of this login is broken and
            # every further search answers the same, so it is treated like an expired session (the batch stops, exit 75)
            raise Exception(
                'Sessione SISTER scaduta o non valida: il portale risponde "An unexpected error occurred while attempting '
                'to deserialize retrieved object" (Error 500, EJBException): chiudi e rifai il login (sister app login --close)'
            )
        text = text.split("Dati della ricerca")[-1].strip()[:1200]
        raise Exception(f"Pagina inattesa dopo la ricerca ({page.url}): {text}")
    await _click_nav(page, ricerca)
    if page in _SEARCH_REUSED:
        _SEARCH_REUSED.discard(page)
        if await page.locator(_PROVINCE_RADIOS).count() == 0 and (
            await page.locator("input[name='immobili'][value='Immobili']").count() == 0
        ):
            log.info("Elenco Omonimi riusato ma la pagina non e' quella attesa: ripeto la ricerca")
            return await _open_record_by_search(page, identifier, tipo_catasto, provincia, omonimo_index)
    return True


async def run_soggetto_documento(
    page, codice_fiscale, tipo_catasto="E", vista="analitica", provincia=None, azienda=False
):
    """Request an analytical/synthetic Visura per Soggetto (XML, differita), once per province.

    vista: 'analitica' or 'sintetica'. The request is submitted after the user solves the CAPTCHA; the
    document then appears under Richieste (download with POST /api/v1/visura/download-documents).
    azienda: ``codice_fiscale`` is a company tax code / VAT number, so search as a legal entity.
    """
    if isinstance(azienda, str):
        azienda = azienda.strip().lower() in ("1", "true", "yes", "si", "on")
    if provincia and provincia.upper() == "NAZIONALE":
        provincia = None
    storica = _SOGGETTO_STORICA_VALUES.get(vista)
    if storica is None:
        raise ValueError(f"vista sconosciuta: {vista!r} (usa {', '.join(_SOGGETTO_STORICA_VALUES)})")
    time0 = time.time()
    page_logger = PageLogger("soggetto_documento")
    log.info("[bold]Visura per Soggetto[/bold] CF=%s vista=%s", codice_fiscale, vista)

    submitted: list[str] = []
    index = 0
    n_province = None
    while True:
        if not await _open_soggetto_province_page(page, codice_fiscale, tipo_catasto, provincia, azienda=azienda):
            return {
                "soggetto": codice_fiscale,
                "richieste": submitted,
                "error": "NESSUNA CORRISPONDENZA TROVATA",
                "page_visits": page_logger.page_visits,
            }
        province = page.locator(_PROVINCE_RADIOS)
        count = await province.count()
        if n_province is None:
            n_province = max(count, 1)
        label = "-"
        if count > 0:
            await province.nth(min(index, count - 1)).check()
            label = (await province.nth(min(index, count - 1)).get_attribute("value") or "").split("#")[0]
        await page.locator("input[name='visura'][value='Visura per Soggetto']").click()
        await page.wait_for_load_state("networkidle", timeout=60000)
        await page_logger.log(page, f"form_visura_soggetto_{index + 1}")

        await page.evaluate(
            """(storica) => {
            const si = document.querySelector('input[name="intestati"][value="1"]');
            if (si && !si.checked) si.click();
            const tipo = document.querySelector('input[name="storica"][value="' + storica + '"]');
            if (tipo) tipo.click();
            if (typeof checkPdfXml === 'function') checkPdfXml(true);
            if (typeof tipoVisuradisplayPdf === 'function' && tipo) tipoVisuradisplayPdf(tipo.value);
            const xml = document.querySelector('input[name="tipoDocFornitura"][value="XML"]');
            if (xml) { xml.parentElement.style.display = ''; xml.checked = true; }
            const differita = document.querySelector('input[name="differita"]');
            if (differita && !differita.checked) differita.checked = true;
        }""",
            storica,
        )
        log.info("Form soggetto: Con intestati, %s, XML, Differita (provincia %s)", vista, label)

        if not await _wait_for_captcha(page):
            inoltra = page.locator("input[name='inoltra'][value='Inoltra'], input[type='submit'][value='Inoltra']")
            if await inoltra.count() > 0:
                await inoltra.click()
                await page.wait_for_load_state("networkidle", timeout=30000)
        await page_logger.log(page, f"visura_soggetto_inoltrata_{index + 1}")
        submitted.append(label)
        index += 1
        if index >= n_province:
            break

    log.info("[green]Visura per Soggetto inoltrata[/green] in %.1fs (%d province)", time.time() - time0, len(submitted))
    return {
        "soggetto": codice_fiscale,
        "vista": vista,
        "richieste": submitted,
        "page_visits": page_logger.page_visits,
    }


async def _extract_owners(page) -> list[dict]:
    """Owners of the selected immobile on the Intestati page (identity from the radios, shares from the table)."""
    owners = [
        parse_intestato_value(value)
        for value in await _radio_values(page, "input[type='radio'][name='intestatoSelezionato']")
    ]
    table = await _extract_intestati_playwright(page)
    for i, row in enumerate(table):
        extra = {
            "titolarita": row.get("Titolarità", ""),
            "quota": row.get("Quota", ""),
            "altri_dati": row.get("Altri dati", ""),
        }
        if i < len(owners):
            owners[i].update(extra)
        else:
            # table without radios (single owner): identify it from the codice fiscale column
            ident = (row.get("Codice fiscale") or "").strip()
            owners.append({"codice_fiscale": ident, "tipo": "azienda" if len(ident) == 11 else "persona", **extra})
    return owners


def _province_elenco(rows: list) -> list[dict]:
    """The "Elenco Province" table (provincia, fabbricati, terreni) of a subject, with the province code of its radio."""

    def count(value) -> int:
        digits = re.sub(r"\D", "", str(value or ""))
        return int(digits) if digits else 0

    elenco = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("Provincia"):
            continue
        codice, _, _ = str(row.get("omonimonazionale") or "").partition("#")
        elenco.append(
            {
                "provincia": str(row["Provincia"]).strip(),
                "codice": codice.strip(),
                "fabbricati": count(row.get("Fabbricati")),
                "terreni": count(row.get("Terreni")),
            }
        )
    return elenco


async def run_soggetto_immobili(
    page,
    codice_fiscale,
    tipo_catasto="E",
    provincia=None,
    con_intestati=False,
    azienda=False,
    omonimo_index=0,
    omonimi_totale=None,
    omonimo_match=None,
    intestati_deadline=None,
):
    """Owner → properties: list every immobile of a persona fisica/giuridica in each province.

    con_intestati: also open the Intestati page of each immobile (property → owners), so that the result holds
    both directions of the ownership graph. No document is requested and no CAPTCHA is involved.
    azienda: ``codice_fiscale`` is a partita IVA (persona giuridica).
    omonimo_index: the record of the homonym page to open (0 = the first).
    intestati_deadline: ``time.monotonic()`` value after which no more owners are read (rows left without ``intestati``
    are counted in ``intestati_non_letti``); a CAPTCHA on the way ends the owner reading too (it is never solved here).
    """
    if isinstance(con_intestati, str):
        con_intestati = con_intestati.lower() in ("1", "true", "yes", "si")
    if isinstance(azienda, str):
        azienda = azienda.lower() in ("1", "true", "yes", "si")
    if provincia and provincia.upper() == "NAZIONALE":
        provincia = None
    time0 = time.time()
    page_logger = PageLogger("soggetto_immobili")
    immobili: list[dict] = []
    province_elenco: list[dict] = []
    soggetti: list[dict] = []  # the subjects of the Elenco Omonimi page (see _LISTED_SUBJECTS)
    index = 0
    n_province = None
    owners_stop = ""
    owners_unread = 0
    record_position = max(int(omonimo_index), 0) + 1
    record_total = max(int(omonimi_totale or record_position), record_position)

    def office_progress(done, total, label, state):
        subject = str(codice_fiscale).strip().replace(" ", "_")
        office = str(label or "-").strip().replace(" ", "_")
        log.info(
            "RUN_LIST_OFFICE_PROGRESS subject=%s record=%d/%d offices=%d/%d province=%s state=%s",
            subject,
            record_position,
            record_total,
            done,
            max(int(total or 1), 1),
            office,
            state,
        )

    async def pick_province(idx):
        """On the "Elenco Province" page: select province ``idx`` and open its Immobili list."""
        radios_prov = page.locator(_PROVINCE_RADIOS)
        count = await radios_prov.count()
        label, nome = "-", ""
        if count > 0:
            pick = radios_prov.nth(min(idx, count - 1))
            label, _, nome = (await pick.get_attribute("value") or "").partition("#")
        office_progress(idx, max(count, 1), label, "opening")
        try:
            if count > 0:
                await pick.check()
            await _click_nav(page, page.locator("input[name='immobili'][value='Immobili']"))
        except Exception:
            office_progress(idx + 1, max(count, 1), label, "failed")
            raise
        return (label, nome.strip()), max(count, 1)

    async def open_list(idx, from_list=False):
        """Open the Immobili list of province ``idx``.

        ``from_list``: the tab is on the Immobili list of the previous province, so *Indietro* returns to the province
        table (one page load) and the search is not repeated. Anything unexpected falls back to the full search.
        """
        if from_list:
            back = page.locator("input[type='submit'][name='indietro']")
            if await back.count() > 0:
                await _click_nav(page, back.first)
                if await page.locator(_PROVINCE_RADIOS).count() > 0:
                    return await pick_province(idx)
        if not await _open_soggetto_province_page(
            page,
            codice_fiscale,
            tipo_catasto,
            provincia,
            azienda=azienda,
            omonimo_index=omonimo_index,
            omonimo_match=omonimo_match,
        ):
            return None
        if not province_elenco:
            province_elenco.extend(_province_elenco(_extract_result_tables(await page.content())))
        soggetti.extend(item for item in _LISTED_SUBJECTS.pop(page, []) if item not in soggetti)
        return await pick_province(idx)

    async def back_to_list(idx, force=False):
        """Back on the Immobili list of province ``idx`` after an Intestati page, with as few page loads as possible.

        The list is still valid after *Indietro* (only a submitted request makes SISTER forget it). Cheapest first: already
        on the list; on the province table (one click on *Immobili*); *Indietro* again (at most twice). The whole search
        runs again only when none of these works, and says which page it found.
        """
        for _ in range(3):
            if await page.locator(list_radios).count() > 0:
                return
            if await page.locator(_PROVINCE_RADIOS).count() > 0:
                await pick_province(idx)
                continue
            back = page.locator(
                "form[action*='IndietroVisImmSogg'] input[type='submit'], input[type='submit'][name='indietro'], "
                "input[type='submit'][value='Indietro'], input[type='button'][value='Indietro']"
            )
            if force and await back.count() == 0:
                break
            if await back.count() == 0:
                break
            await _click_nav(page, back.first)
        if await page.locator(list_radios).count() == 0:
            log.warning("Lista immobili non ritrovata dopo Indietro (pagina: %s): ripeto la ricerca", page.url)
            try:  # which controls the page offers, to find the right "back" control (the page itself is not saved)
                controls = await page.eval_on_selector_all(
                    "input[type='submit'],input[type='button'],input[type='radio'],a",
                    "els => els.slice(0, 25).map(e => (e.tagName + ':' + (e.name || '') + '=' + (e.value || e.textContent || '').trim().slice(0, 20)))",
                )
                log.warning("Controlli della pagina %s: %s", page.url.rsplit("/", 1)[-1], "; ".join(controls))
            except Exception:  # noqa: BLE001 (diagnostics only)
                pass
            await open_list(idx)

    while True:
        opened = await open_list(index, from_list=index > 0)
        if opened is None:
            return {
                "soggetto": codice_fiscale,
                "province": [],
                "immobili": [],
                "total_results": 0,
                "error": _SEARCH_ERROR.pop(page, NO_MATCH_ERROR),
                "page_visits": page_logger.page_visits,
            }
        (label, provincia_nome), count = opened
        if n_province is None:
            n_province = count
        await page_logger.log(page, f"immobili_{index + 1}")
        refinement_error = _criteria_refinement(await page.inner_text("body"))
        if refinement_error:
            office_progress(index + 1, n_province, label, "failed")
            return {
                "soggetto": codice_fiscale,
                "province": province_elenco,
                "immobili": immobili,
                "total_results": len(immobili),
                "needs_refinement": True,
                "error": refinement_error,
                "page_visits": page_logger.page_visits,
            }
        if index == 0:
            chosen = await _selected_subject(page)
            if chosen and not any(item.get("codice_fiscale") == chosen["codice_fiscale"] for item in soggetti):
                soggetti.append(chosen)

        rows = _extract_result_tables(await page.content()) or []
        list_radios = "input[type='radio'][name='visImmSel'], input[type='radio'][property='visImmSel']"
        started = time.monotonic()
        values = await _radio_values(page, list_radios)
        log.info("Elenco immobili %s: %d righe lette in %.1fs", label, len(rows), time.monotonic() - started)
        batch = []
        for i, value in enumerate(values):
            row = dict(rows[i]) if i < len(rows) and isinstance(rows[i], dict) else {}
            row["provincia"] = label
            row["provincia_nome"] = provincia_nome
            row["visImmSel"] = value
            batch.append(row)

        if con_intestati:
            for i, row in enumerate(batch):
                if owners_stop:
                    break  # no "intestati" key: not read, as opposed to a property with no owners
                if intestati_deadline is not None and time.monotonic() > intestati_deadline:
                    owners_stop = "tempo massimo raggiunto"
                    break
                row["intestati"] = []
                try:
                    radios = page.locator(list_radios)
                    if await radios.count() <= i:
                        opened = await open_list(index)
                        radios = page.locator(list_radios)
                    await radios.nth(i).check()
                    button = page.locator("input[name='intestati'][value='Intestati']")
                    if await button.count() == 0:
                        continue  # e.g. bene comune non censibile
                    await _click_nav(page, button)
                    if await page.locator("input[name='inCaptchaChars']").count() > 0:
                        row.pop("intestati", None)
                        owners_stop = "CAPTCHA richiesto"
                        log.warning("CAPTCHA sulla pagina Intestati: letture degli intestati interrotte")
                        break
                    row["intestati"] = await _extract_owners(page)
                    log.info("Intestati %d/%d (%s): %d", i + 1, len(batch), label, len(row["intestati"]))
                    await back_to_list(index)
                except Exception as e:
                    row["intestati_error"] = str(e)[:200]
                    log.warning("Intestati non letti per immobile %d: %s", i + 1, e)
                    try:
                        await back_to_list(index, force=True)
                    except Exception as back_error:  # noqa: BLE001
                        # the list is lost: keep the properties already read (with their owners) instead of failing the
                        # whole record; the rest has no "intestati" key (not read)
                        owners_stop = f"lista immobili persa: {str(back_error)[:80]}"
                        log.warning(
                            "Lista immobili non recuperata (%s): tengo i %d immobili letti", back_error, len(batch)
                        )
                        break

        if owners_stop:
            owners_unread += sum(1 for row in batch if "intestati" not in row)
            if owners_stop == "CAPTCHA richiesto":  # back to the list so the flow can go on without owners
                back = page.locator("input[type='submit'][name='indietro']")
                if await back.count() > 0:
                    await _click_nav(page, back.first)
        immobili.extend(batch)
        office_progress(index + 1, n_province, label, "completed")
        index += 1
        if index >= n_province:
            break

    log.info("[green]Immobili soggetto[/green] %s: %d in %.1fs", codice_fiscale, len(immobili), time.time() - time0)
    return {
        "soggetto": codice_fiscale,
        "ambito": provincia or "NAZIONALE",  # the office searched: only a national search lists every property
        "soggetti": soggetti,
        "province": province_elenco,
        "immobili": immobili,
        "total_results": len(immobili),
        "page_visits": page_logger.page_visits,
        **({"intestati_interrotti": owners_stop, "intestati_non_letti": owners_unread} if owners_stop else {}),
    }


# --- persona giuridica: every registry record of a code, appended into one result ---------------------------


def _int_field(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _omonimi_records(rows) -> list[dict]:
    """The registry records of the SceltaOmonimi table: one row per record that carries the searched code."""
    records = []
    for row in rows or []:
        if isinstance(row, dict) and row.get("omonimoSelezionato"):
            records.append(
                {
                    "denominazione": str(row.get("Denominazione") or "").strip(),
                    "sede": str(row.get("Sede") or "").strip(),
                    "codice_fiscale": str(row.get("Codice Fiscale") or "").strip(),
                }
            )
    return records


def _session_lost(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "sessione" in text and ("scaduta" in text or "non valida" in text)


def _append_omonimo(combined: dict, index: int, record: dict, result: dict | None, error: str | None = None) -> None:
    """Append the properties of record ``index`` (0-based) to the combined result of the code.

    Every property row keeps the record it was found under (``omonimo`` = 1-based position, ``omonimo_denominazione``,
    ``omonimo_sede``); the per-province counts are summed; ``omonimi`` gets one summary line per record.
    """
    result = result or {}
    rows = result.get("immobili") or []
    for row in rows:
        combined["immobili"].append(
            {
                **row,
                "omonimo": index + 1,
                "omonimo_denominazione": record.get("denominazione", ""),
                "omonimo_sede": record.get("sede", ""),
            }
        )
    for entry in result.get("province") or []:
        key = (entry.get("codice"), entry.get("provincia"))
        seen = combined["province"].setdefault(key, {**entry, "fabbricati": 0, "terreni": 0})
        seen["fabbricati"] += entry.get("fabbricati", 0)
        seen["terreni"] += entry.get("terreni", 0)
    combined["page_visits"].extend(result.get("page_visits") or [])
    summary = {
        "indice": index + 1,
        "denominazione": record.get("denominazione", ""),
        "sede": record.get("sede", ""),
        "codice_fiscale": record.get("codice_fiscale", ""),
        "immobili": len(rows),
        "province": [e.get("provincia") for e in result.get("province") or []],
    }
    if result.get("intestati_interrotti"):
        summary["intestati_interrotti"] = result["intestati_interrotti"]
        summary["intestati_non_letti"] = result.get("intestati_non_letti", 0)
    if error or result.get("error"):
        summary["errore"] = str(error or result.get("error"))[:300]
    combined["omonimi"].append(summary)


async def run_visura_persona_giuridica(
    page,
    identificativo,
    tipo_catasto="E",
    provincia=None,
    motivo="Esplorazione",
    per_conto_di=None,
):
    """Search a legal entity (partita IVA / codice fiscale / denominazione) and list its immobili.

    SISTER answers a code with one row per *registry record* that carries it (the same code can be stored under many
    denominazioni and sedi: ANAS has hundreds). Each record is a different subject with its own properties, so each one
    is opened in turn (Ricerca → Elenco Province → Immobili) and **all the results are appended into one result for the
    code**: ``immobili`` holds every property with the record it belongs to (``omonimo``, ``omonimo_denominazione``,
    ``omonimo_sede``), ``omonimi`` one summary line per record, ``province`` the summed province table.

    Optional form fields (``sister query azienda --omonimo-da N --max-omonimi N``):

    * ``omonimo_da``: first record to open (1-based, default 1) — to continue an incomplete result;
    * ``max_omonimi``: at most this many records in this request (default: all).

    A long list is not run past ``SISTER_OMONIMI_MAX_SECONDS`` (150: a client waits 300 s for an answer) or a lost SISTER session: the result is then
    ``incompleta`` and ``omonimo_prossimo`` is the record to continue from, so nothing already read is lost.
    """
    fields = current_form_fields()
    first = max(_int_field(fields.get("omonimo_da"), 1), 1)
    cap = max(_int_field(fields.get("max_omonimi"), 0), 0)
    budget = float(os.getenv("SISTER_OMONIMI_MAX_SECONDS", "150") or 0)
    started = time.monotonic()
    # owners of every property (Intestati page, no CAPTCHA): one page per property, so they get their own time budget
    with_owners = str(fields.get("con_intestati") or "").strip().lower() in ("1", "true", "yes", "si", "on")
    owners_deadline = None
    if with_owners:
        owners_budget = float(os.getenv("SISTER_INTESTATI_MAX_SECONDS", "420") or 0)
        if owners_budget:
            owners_deadline = started + owners_budget
            budget = max(budget, owners_budget)

    found = await _search_persona_giuridica(
        page, identificativo, tipo_catasto=tipo_catasto, provincia=provincia, motivo=motivo, per_conto_di=per_conto_di
    )
    if found.get("error"):
        return found
    records = _omonimi_records(found.get("immobili"))
    listed = bool(records)  # False: SISTER went straight to the province table (one subject, no homonym step)
    if not listed:
        records = [{"denominazione": "", "sede": "", "codice_fiscale": str(identificativo)}]
    total = len(records)
    last = min(total, first - 1 + cap) if cap else total
    log.info("Persona giuridica %s: %d record, apro da %d a %d", identificativo, total, first, last)

    combined: dict = {"immobili": [], "province": {}, "omonimi": [], "page_visits": []}
    index, failures, stopped = first - 1, 0, None
    while index < last:
        if budget and index > first - 1 and time.monotonic() - started > budget:
            stopped = "tempo massimo raggiunto"
            break
        record = records[index]
        try:
            result = await run_soggetto_immobili(
                page,
                identificativo,
                tipo_catasto=tipo_catasto,
                provincia=provincia,
                azienda=True,
                omonimo_index=index if listed else 0,
                omonimi_totale=total,
                con_intestati=with_owners and not combined.get("owners_stop"),
                intestati_deadline=owners_deadline,
            )
            if result.get("intestati_interrotti") == "CAPTCHA richiesto":
                combined["owners_stop"] = True  # the other records are read without owners
            failures = 0
            _append_omonimo(combined, index, record, result)
            if result.get("needs_refinement") and provincia is None and _seat_province(record):
                # narrower scope: the same record searched from the office of its seat's province (SISTER's limit is per query)
                narrow = _seat_province(record)
                log.info(
                    "Record %d/%d di %s rifiutato da SISTER: riprovo dall'ufficio %s",
                    index + 1,
                    total,
                    identificativo,
                    narrow,
                )
                try:
                    retry = await run_soggetto_immobili(
                        page,
                        identificativo,
                        tipo_catasto=tipo_catasto,
                        provincia=narrow,
                        azienda=True,
                        omonimo_index=0,
                        omonimi_totale=total,
                        omonimo_match=record,
                        con_intestati=with_owners and not combined.get("owners_stop"),
                        intestati_deadline=owners_deadline,
                    )
                except Exception as exc:  # noqa: BLE001 (keep the first refusal as the answer for this record)
                    if _session_lost(exc):
                        raise
                    log.warning("Ripetizione ristretta di %s (%s) non riuscita: %s", identificativo, narrow, exc)
                else:
                    if not retry.get("needs_refinement") and not retry.get("error"):
                        retry["ristretto_a"] = narrow
                        combined["immobili"] = [
                            r for r in combined["immobili"] if r.get("omonimo") != index + 1
                        ]  # drop partial rows
                        combined["omonimi"].pop()  # the refused attempt's summary line
                        result = retry
                        _append_omonimo(combined, index, record, result)
                        combined["omonimi"][-1].pop("errore", None)
                        combined["omonimi"][-1]["ristretto_a"] = narrow
                        index += 1
                        continue
            if result.get("needs_refinement"):
                # SISTER refused this one record (too many rows or its time limit). Records are independent subjects:
                # note it (its summary line carries the message) and read the others instead of ending the whole code.
                combined.setdefault("da_affinare", []).append(index + 1)
                combined["error"] = result.get("error") or "Affinare i criteri di ricerca."
        except Exception as exc:  # noqa: BLE001 (one record must not lose the others)
            if _session_lost(exc):
                if not combined["omonimi"]:
                    raise
                stopped = "sessione SISTER scaduta"
                break
            failures += 1
            log.warning("Record %d/%d di %s non letto: %s", index + 1, total, identificativo, exc)
            _append_omonimo(combined, index, record, None, error=str(exc))
            if failures >= 3:
                stopped = f"3 errori consecutivi: {exc}"
                break
        index += 1
        log.info(
            "[green]%s[/green] record %d/%d: %d immobili finora",
            identificativo,
            index,
            total,
            len(combined["immobili"]),
        )

    done = len(combined["omonimi"])
    all_failed = done > 0 and all(s.get("errore") for s in combined["omonimi"])
    incomplete = index < total
    out = {
        "soggetto": identificativo,
        "ambito": provincia or "NAZIONALE",
        "soggetti": [
            omonimo_details(row, i + 1, False)
            for i, row in enumerate(
                r for r in found.get("immobili") or [] if isinstance(r, dict) and r.get("omonimoSelezionato")
            )
        ],
        "omonimi": combined["omonimi"],
        "omonimi_totale": total,
        "omonimi_elaborati": done,
        "incompleta": incomplete,
        "omonimo_prossimo": index + 1 if incomplete else None,
        "province": list(combined["province"].values()),
        "immobili": combined["immobili"],
        "total_results": len(combined["immobili"]),
        "page_visits": combined["page_visits"],
    }
    if stopped:
        out["interrotta"] = stopped
    if combined.get("da_affinare"):
        out["omonimi_da_affinare"] = combined["da_affinare"]
        if len(combined["da_affinare"]) >= done:  # every record opened was refused: nothing to show but the refusal
            out["needs_refinement"] = True
            out["error"] = combined["error"]
    if all_failed and not out.get("error"):
        out["error"] = combined["omonimi"][0]["errore"]
    return out
