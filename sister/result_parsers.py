"""Pure parsers for the composite strings SISTER puts in its HTML result pages.

The portal packs several facts into one cell or one hidden ``value``: ``RA/103`` is sezione + foglio,
``Proprieta' per 1/2`` is diritto + quota, ``ROSSI MARIO a RAVENNA (RA) il 01/01/1970`` is name + birth place + birth
date, and the radio of every listed immobile carries the catasto comune code. Splitting them here (no browser, no
database) gives the extraction code and the persistence layer one normalised view of what a page returned.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

_SPACES = re.compile(r"\s+")
_AMOUNT = re.compile(r"\d[\d.]*(?:,\d+)?")
_PERSON_ID = re.compile(r"^[A-Z0-9]{16}$")
_COMPANY_ID = re.compile(r"^\d{11}$")
_IDENTIFIER = re.compile(r"^(?:[A-Z0-9]{16}|\d{11})$")
_DATE = re.compile(r"\b(\d{2}/\d{2}/\d{4})\b")
_SHARE = re.compile(r"(\d+(?:[.,]\d+)?\s*/\s*\d+|\d+(?:[.,]\d+)?\s*%)")


def squeeze(value: Any) -> str:
    """Collapse whitespace (portal cells carry newlines and non-breaking spaces)."""
    return _SPACES.sub(" ", str(value if value is not None else "").replace("\xa0", " ")).strip()


def clean_amount(value: Any) -> str | None:
    """``R.Euro:557,77`` / ``Euro: 189,80`` → ``557,77`` / ``189,80`` (Italian decimal format kept); None when empty."""
    text = squeeze(value)
    if not text:
        return None
    found = _AMOUNT.search(text)
    return found.group(0) if found else None


def land_area_m2(row: dict) -> int | None:
    """The terreni list gives the area as three columns, ``ha`` / ``are`` / ``ca`` → square metres (None if absent)."""
    if not any(key in row for key in ("ha", "are", "ca")):
        return None
    try:
        return (
            int(squeeze(row.get("ha")) or 0) * 10000
            + int(squeeze(row.get("are")) or 0) * 100
            + int(squeeze(row.get("ca")) or 0)
        )
    except ValueError:
        return None


def split_foglio(value: Any) -> tuple[str, str]:
    """``RA/103`` → (``RA``, ``103``): the prefix is the sezione urbana/censuaria. ``103`` → (``""``, ``103``)."""
    text = squeeze(value)
    if "/" in text:
        section, _, sheet = text.partition("/")
        return section.strip().upper(), sheet.strip()
    return "", text


def identifier_kind(identifier: str | None) -> str | None:
    """``person`` (16-character codice fiscale), ``legal_entity`` (11-digit partita IVA / CF) or None."""
    ident = squeeze(identifier).upper()
    if _COMPANY_ID.match(ident):
        return "legal_entity"
    if _PERSON_ID.match(ident):
        return "person"
    return None


def gender_from_codice_fiscale(codice_fiscale: str | None) -> str | None:
    """The day of birth of a female codice fiscale is increased by 40 (characters 10-11)."""
    ident = squeeze(codice_fiscale).upper()
    if identifier_kind(ident) != "person" or not ident[9:11].isdigit():
        return None
    return "F" if int(ident[9:11]) > 40 else "M"


def birth_code_from_codice_fiscale(codice_fiscale: str | None) -> str | None:
    """Belfiore code of the birth place (characters 12-15), e.g. ``H501``; foreign states start with ``Z``."""
    ident = squeeze(codice_fiscale).upper()
    if identifier_kind(ident) != "person":
        return None
    code = ident[11:15]
    return code if re.fullmatch(r"[A-Z]\d{3}", code) else None


def _parse_date(value: Any) -> date | None:
    match = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", squeeze(value))
    if not match:
        return None
    try:
        return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    except ValueError:
        return None


_CF_MONTHS = "ABCDEHLMPRST"  # letter -> month 1..12 (characters 9 of a personal codice fiscale)
_MAX_AGE = 105  # beyond this a two-digit year is read as the later century


def birth_date_from_codice_fiscale(
    codice_fiscale: str | None, as_of: date | None = None, *, partial: str = ""
) -> str | None:
    """Full birth date (``DD/MM/YYYY``) written in a personal codice fiscale, or ``None`` when it is not safe to say.

    The fiscal code has a two-digit year, so the century is chosen from ``as_of`` (default today): the 2000s unless the
    person would then be unborn, the 1900s unless they would then be over ``_MAX_AGE``. Years that satisfy both (for
    2026: 21-26, a newborn or a centenarian) are ambiguous and return ``None``. ``partial`` is the portal's degraded date
    (``/0/08/``, see ``parse_xml_nominativo``): when given, its day must agree with the code's, otherwise the code and
    the document describe different people and nothing is derived.
    """
    ident = squeeze(codice_fiscale).upper()
    if identifier_kind(ident) != "person":
        return None
    match = re.match(r"^[A-Z]{6}(\d{2})([A-Z])(\d{2})", ident)
    if not match or match.group(2) not in _CF_MONTHS:
        return None
    year2, month, day = int(match.group(1)), _CF_MONTHS.index(match.group(2)) + 1, int(match.group(3))
    day = day - 40 if day > 40 else day
    if partial:
        parts = re.findall(r"\d+", partial)
        if len(parts) >= 2 and int(parts[1]) != day:
            return None
    reference = as_of or date.today()
    later, earlier = 2000 + year2, 1900 + year2
    later_ok = later <= reference.year
    earlier_ok = reference.year - earlier <= _MAX_AGE
    if later_ok and earlier_ok:
        return None  # newborn or centenarian: ambiguous
    year = later if later_ok else earlier
    try:
        return date(year, month, day).strftime("%d/%m/%Y")
    except ValueError:
        return None


def correct_century(date_text: str, codice_fiscale: str | None, as_of: date | None = None) -> str:
    """Undo the portal's two-digit-year habit: someone born in 2008 is printed ``01/04/1908`` and so looks 118 years old.

    The date is replaced by the one in the codice fiscale only when the day and month agree, the years differ by exactly
    a century and the printed one would make the person older than ``_MAX_AGE``. Everything else comes back unchanged.
    """
    printed = _parse_date(date_text)
    derived = _parse_date(birth_date_from_codice_fiscale(codice_fiscale, as_of))
    if printed is None or derived is None:
        return date_text
    reference = as_of or date.today()
    if (
        (printed.day, printed.month) == (derived.day, derived.month)
        and printed.year == derived.year - 100
        and reference.year - printed.year > _MAX_AGE
    ):
        return derived.strftime("%d/%m/%Y")
    return date_text


def parse_titolarita(value: Any) -> dict[str, str]:
    """``Proprieta' per 1/2`` → ``{right_type: "Proprieta'", ownership_share: "1/2"}``.

    The Intestati table has diritto and quota in separate columns; the subject/property lists combine them. Anything
    after the quota (``in regime di comunione dei beni``) is kept under ``note``.
    """
    text = squeeze(value)
    if not text:
        return {}
    match = re.match(r"^(?P<type>.*?)\s+per\s+(?P<rest>.*)$", text, flags=re.IGNORECASE)
    if not match:
        return {"right_type": text}
    share = _SHARE.search(match.group("rest"))
    if not share:
        return {"right_type": text}
    out = {
        "right_type": clean_right_description(match.group("type")),
        "ownership_share": share.group(1).replace(" ", ""),
    }
    note = squeeze(match.group("rest").replace(share.group(0), "", 1)).strip(" ,;-")
    if note:
        out["note"] = note
    return out


def parse_period(value: Any) -> tuple[str, str]:
    """``dal 01/01/2020 al 31/12/2023`` / ``dall'impianto al 31/12/2023`` → (start, end) as DD/MM/YYYY (or "")."""
    text = squeeze(value)
    dates = _DATE.findall(text)
    if not dates:
        return "", ""
    if re.search(r"\bdal\b.*\bal\b", text) and len(dates) >= 2:
        return dates[0], dates[1]
    if re.search(r"\bdal\b", text) and "dall'impianto" not in text.lower():
        return dates[0], ""
    return "", dates[-1]


def parse_ubicazione(value: Any) -> dict[str, str]:
    """``RAVENNA(RA) VIA EL ALAMEIN n. 2 Piano T-1`` → municipality, province, address.

    Terreni of comuni with sezioni read ``PISOGNE(BS) Sez: A``: the sezione goes to ``section``, not the address.
    """
    text = squeeze(value)
    match = re.match(r"^(?P<comune>.+?)\s*\((?P<prov>[A-Za-z]{2})\)\s*(?P<address>.*)$", text)
    if not match:
        return {"address": text} if text else {}
    address = match.group("address").strip()
    out = {
        "municipality": match.group("comune").strip(),
        "province": match.group("prov").upper(),
    }
    section = re.match(r"^Sez(?:ione)?\.?:?\s*(?P<section>\S+)\s*(?P<rest>.*)$", address, flags=re.IGNORECASE)
    if section:
        out["section"] = section.group("section")
        address = section.group("rest").strip()
    out["address"] = address
    return out


def parse_classamento(value: Any) -> dict[str, str]:
    """``Zona 1 Cat.A/4`` → census_zone ``1``, category ``A/4`` (the soggetto list combines them)."""
    text = squeeze(value)
    out: dict[str, str] = {}
    zone = re.search(r"\bZona\s+(\S+)", text, flags=re.IGNORECASE)
    if zone:
        out["census_zone"] = zone.group(1)
    category = re.search(r"\bCat\.?\s*([A-Z]\s*/?\s*\d+)", text, flags=re.IGNORECASE)
    if category:
        out["category"] = re.sub(r"\s+", "", category.group(1)).upper()
    return out


def parse_nominativo(value: Any) -> dict[str, str]:
    """Split the "Nominativo o denominazione" cell of the Intestati table.

    * persona fisica: ``ROSSI MARIO a RAVENNA (RA) il 01/01/1970`` → name, birth_place, birth_province, birth_date;
    * persona giuridica: ``ROSSI S.R.L. con sede in MONZA (MB)`` → name, registered_office.
    """
    text = squeeze(value)
    if not text:
        return {}
    person = re.match(
        r"^(?P<name>.+?)\s+a\s+(?P<place>.+?)\s*(?:\((?P<prov>[A-Za-z]{2,3})\))?\s+il\s+(?P<date>\d{2}/\d{2}/\d{4})$",
        text,
        flags=re.IGNORECASE,
    )
    if person:
        name = re.sub(r"\s+nat[oa]$", "", person.group("name").strip(), flags=re.IGNORECASE)
        out = {"name": name, "birth_place": person.group("place").strip(), "birth_date": person.group("date")}
        if re.search(r"\snat[oa]\s+a\s", text, flags=re.IGNORECASE):
            out["sex"] = "F" if re.search(r"\snata\s+a\s", text, flags=re.IGNORECASE) else "M"
        if person.group("prov"):
            out["birth_province"] = person.group("prov").upper()
        return out
    company = re.match(
        r"^(?P<name>.+?)\s+con\s+sede\s+in\s+(?P<place>.+?)\s*(?:\((?P<prov>[A-Za-z]{2})\))?$",
        text,
        flags=re.IGNORECASE,
    )
    if company:
        sede = company.group("place").strip()
        if company.group("prov"):
            sede = f"{sede} ({company.group('prov').upper()})"
        return {"name": company.group("name").strip(), "registered_office": sede}
    return {"name": text}


def split_person_name(name: str | None, *, has_birth_data: bool = True) -> tuple[str | None, str | None]:
    """Cognome / nome of a persona fisica.

    The portal prints ``COGNOME NOME`` with no separator, so a split is only safe for exactly two words; longer
    names (compound surnames, several given names) are left to the caller as the full display name.
    """
    words = squeeze(name).split(" ") if name else []
    if has_birth_data and len(words) == 2:
        return words[0], words[1]
    return None, None


def parse_place(value: Any) -> tuple[str, str]:
    """``RAVENNA (RA)`` → (municipality, province)."""
    text = squeeze(value)
    match = re.match(r"^(?P<m>.*?)\s*\((?P<p>[A-Za-z]{2,3})\)$", text)
    if match:
        return match.group("m").strip(), match.group("p").upper()
    return text, ""


def parse_vis_imm_sel(value: Any) -> dict[str, str]:
    """Decode the ``visImmSel`` radio value of a listed immobile.

    ``634568#634568#F#RA/103#1714#H199##2# #RAVENNA`` → id, catasto (F/T), sezione, foglio, particella, the catasto
    comune code (``H199``, not the ISTAT code), subalterno and the comune name. Terreni rows leave the sub empty
    (``…#G273### #PALERMO``). Fields the radio leaves blank are omitted.
    """
    parts = [part for part in (value or "").split("#")] if isinstance(value, str) else []
    if len(parts) < 6:
        return {}
    section, sheet = split_foglio(parts[3])
    out = {
        "id_immobile": parts[0].strip(),
        "catasto": parts[2].strip(),
        "section": section,
        "sheet": sheet,
        "parcel": parts[4].strip(),
        "municipality_code": parts[5].strip(),
        "subunit": parts[7].strip() if len(parts) > 7 else "",
        "municipality": parts[9].strip() if len(parts) > 9 else "",
    }
    return {key: val for key, val in out.items() if val}


def parse_intestato_value(value: str) -> dict:
    """Decode an ``intestatoSelezionato`` radio value.

    Persona fisica: ``id#id#COGNOME NOME #CF#SESSO#LUOGO (PR)#GG/MM/AAAA``;
    persona giuridica: ``id#0#DENOMINAZIONE#SEDE (PR)#PARTITA IVA``.
    """
    parts = [part.strip() for part in (value or "").split("#")]
    ident = next((part for part in parts if _IDENTIFIER.match(part)), "")
    owner: dict = {"codice_fiscale": ident, "tipo": "azienda" if len(ident) == 11 else "persona"}
    if owner["tipo"] == "persona" and len(parts) >= 7:
        owner.update(nome=parts[2], sesso=parts[4], luogo_nascita=parts[5], data_nascita=parts[6])
    elif len(parts) >= 5:
        owner.update(nome=parts[2], sede=parts[3])
    return owner


_SOURCE_DATE = re.compile(r"\bdel\s+(\d{2}/\d{2}/\d{4})")


def mutation_date_from_source(source: Any):
    """The date of an ownership act from its description, when the XML has no ``DataMutazione``.

    ``Atto del 25/06/2013 Pubblico ufficiale …`` → 2013-06-25; ``SUCCESSIONE TESTAMENTARIA di X del 20/10/2019 …`` → 2019-10-20.
    The first ``del GG/MM/AAAA`` is the act's own date (the later ones are registration dates). None when there is none.
    """
    found = _SOURCE_DATE.search(squeeze(source))
    return parse_it_date(found.group(1)) if found else None


def parse_omonimo_value(value: Any) -> dict[str, str]:
    """Decode an ``omonimoSelezionato`` radio value of the *Elenco Omonimi* page (the page after a code search).

    Persona fisica: ``id#0#COGNOME#NOME#CODICE FISCALE#LUOGO#GG/MM/AAAA#PR``;
    persona giuridica: ``id#0#DENOMINAZIONE#SEDE (PR)#CODICE FISCALE``. Blank parts are omitted; an unreadable value gives ``{}``.
    """
    parts = [squeeze(part) for part in str(value or "").split("#")]
    at = next((i for i, part in enumerate(parts) if _IDENTIFIER.match(part)), None)
    if at is None:
        return {}
    code = parts[at]
    if len(code) == 16:
        out = {"tipo": "persona", "codice_fiscale": code}
        if at >= 2:
            out.update(cognome=parts[at - 2], nome=parts[at - 1])
        for offset, key in ((1, "luogo_nascita"), (2, "data_nascita"), (3, "provincia_nascita")):
            if at + offset < len(parts):
                out[key] = parts[at + offset]
    else:
        out = {"tipo": "azienda", "codice_fiscale": code}
        if at >= 2:
            out.update(denominazione=parts[at - 2], sede=parts[at - 1])
    return {key: val for key, val in out.items() if val}


_SELECTED_PERSON = re.compile(
    r"Cognome:\s*(?P<cognome>.+?)\s+Nome:\s*(?P<nome>.+?)\s+Data di Nascita:\s*(?P<data>\d{2}/\d{2}/\d{4})\s+"
    r"Comune di Nascita:\s*(?P<luogo>.+?)\s*(?:\((?P<prov>[A-Za-z]{2})\))?\s+Codice Fiscale:\s*(?P<cf>[A-Z0-9]{16})",
    re.I,
)
_SELECTED_COMPANY = re.compile(
    r"Denominazione:\s*(?P<den>.+?)\s+Sede:\s*(?P<sede>.+?)\s+(?:Codice Fiscale|Partita IVA|P\.? ?IVA)\s*:?\s*(?P<cf>\d{11})",
    re.I,
)


def parse_soggetto_selezionato(text: Any) -> dict[str, Any]:
    """The "Soggetto selezionato" block of the *Elenco immobili* page: who the properties belong to.

    ``Cognome: CORTESI Nome: MAURIZIO Data di Nascita: 07/09/1959 Comune di Nascita: RAVENNA (RA) Codice Fiscale: CRT…``
    (persona fisica) or ``Denominazione: … Sede: … Codice Fiscale: …`` (persona giuridica). Anything else gives ``{}``.
    """
    flat = squeeze(text)
    if "Soggetto selezionato" in flat:  # leave out the rest of the page (menus, the search that was run)
        flat = flat.split("Soggetto selezionato", 1)[1]
    person = _SELECTED_PERSON.search(flat)
    if person:
        out = {
            "tipo": "persona",
            "codice_fiscale": person["cf"].upper(),
            "cognome": squeeze(person["cognome"]),
            "nome": squeeze(person["nome"]),
            "data_nascita": person["data"],
            "luogo_nascita": squeeze(person["luogo"]),
            "provincia_nascita": (person["prov"] or "").upper(),
        }
    else:
        company = _SELECTED_COMPANY.search(flat)
        if not company:
            return {}
        out = {
            "tipo": "azienda",
            "codice_fiscale": company["cf"],
            "denominazione": squeeze(company["den"]),
            "sede": squeeze(company["sede"]),
        }
    out.update(indice=1, selezionato=True, fonte="Soggetto selezionato")
    return {key: val for key, val in out.items() if val not in ("", None)}


def _row_value(row: dict, *keys: str) -> str:
    folded = {squeeze(k).casefold(): v for k, v in row.items()}
    for key in keys:
        value = squeeze(folded.get(key.casefold()))
        if value:
            return value
    return ""


def omonimo_details(row: dict, index: int, selected: bool = False) -> dict[str, Any]:
    """Everything the *Elenco Omonimi* page says about one listed subject (person or company).

    The table cells win over the radio value, which fills what the table does not show. ``riga`` keeps the whole row as the
    portal wrote it, so nothing the page shows is lost.
    """
    out: dict[str, Any] = parse_omonimo_value(row.get("omonimoSelezionato"))
    for key, cells in (
        ("cognome", ("Cognome",)),
        ("nome", ("Nome",)),
        ("sesso", ("Sesso",)),
        ("data_nascita", ("Data di nascita", "Data nascita")),
        ("luogo_nascita", ("Luogo di nascita", "Luogo nascita")),
        ("denominazione", ("Denominazione",)),
        ("sede", ("Sede",)),
        ("codice_fiscale", ("Codice Fiscale", "Codice fiscale")),
    ):
        value = _row_value(row, *cells)
        if value:
            out[key] = value.upper() if key == "codice_fiscale" else value
    place = re.match(r"^(.*?)\s*\(([A-Za-z]{2})\)\s*$", out.get("luogo_nascita", ""))
    if place:  # 'ERICE (TP)' → place and province
        out["luogo_nascita"] = place.group(1)
        out.setdefault("provincia_nascita", place.group(2).upper())
    code = out.get("codice_fiscale", "")
    out["tipo"] = (
        "azienda" if _COMPANY_ID.match(code) or (out.get("denominazione") and not out.get("cognome")) else "persona"
    )
    out["indice"] = index
    out["selezionato"] = selected
    out["riga"] = {k: v for k, v in row.items() if k != "omonimoSelezionato"}
    return {key: val for key, val in out.items() if val not in ("", None)}


_NOMINATIVO_KEYS = ("Nominativo o denominazione", "Nominativo", "nome", "Denominazione")
_CF_KEYS = ("Codice fiscale", "Codice Fiscale", "codice_fiscale", "CF")


def _first(source: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = squeeze(source.get(key))
        if value:
            return value
    return ""


def normalize_owner(raw: dict, as_of: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """One owner, whatever page or document it came from → (subject fields, right fields).

    Understands the Intestati table row (``Nominativo o denominazione`` / ``Codice fiscale`` / ``Titolarità`` /
    ``Quota``), the decoded radio (``nome`` / ``sesso`` / ``luogo_nascita`` / ``data_nascita``) and the XML
    ``Intestato`` (``Nominativo`` / ``CF`` / ``DirittiReali``). Subject keys follow ``get_or_create_subject`` plus
    ``birth_province`` / ``birth_municipality`` (resolved to a place by the caller); right keys follow
    ``get_or_create_right``. Empty values are omitted. ``as_of`` (DD/MM/YYYY) is the visura's reference date: a
    right ending on it is still held, so it gets no end date.
    """
    subject: dict[str, Any] = {}
    right: dict[str, Any] = {}

    identifier = _first(raw, _CF_KEYS).upper()
    kind = identifier_kind(identifier)
    if identifier:
        subject["fiscal_code"] = identifier

    nominativo = _first(raw, _NOMINATIVO_KEYS)
    parsed = parse_nominativo(nominativo)
    if ";" in nominativo or "DirittiReali" in raw:  # the XML spells name, birth data and place differently
        xml_parsed = parse_xml_nominativo(nominativo)
        if (
            xml_parsed.get("birth_date")
            or xml_parsed.get("birth_date_partial")
            or xml_parsed.get("registered_office")
            or xml_parsed.get("note")
        ):
            parsed = {key: value for key, value in xml_parsed.items() if key != "birth_place"}
            place, province = parse_place(xml_parsed.get("birth_place", ""))
            if place:
                parsed["birth_place"], parsed["birth_province"] = place, province
    name = parsed.get("name") or ""
    if raw.get("Cognome") or raw.get("Nome"):
        subject["last_name"] = squeeze(raw.get("Cognome")) or None
        subject["first_name"] = squeeze(raw.get("Nome")) or None
        name = name or " ".join(part for part in (squeeze(raw.get("Cognome")), squeeze(raw.get("Nome"))) if part)
    if name:
        subject["display_name"] = name

    birth_place = parsed.get("birth_place", "")
    birth_province = parsed.get("birth_province", "")
    if raw.get("luogo_nascita"):
        birth_place, birth_province = parse_place(raw["luogo_nascita"])
    birth_date = parsed.get("birth_date") or squeeze(raw.get("data_nascita")) or squeeze(raw.get("DataNascita"))
    if birth_date and kind == "person":
        birth_date = correct_century(birth_date, identifier, _parse_date(as_of))
    if not birth_date and kind == "person":
        # a degraded or absent date: the codice fiscale carries the whole thing (None when ambiguous or inconsistent)
        birth_date = (
            birth_date_from_codice_fiscale(identifier, _parse_date(as_of), partial=parsed.get("birth_date_partial", ""))
            or ""
        )
    if birth_date:
        subject["date_of_birth"] = birth_date
    if birth_place:
        subject["birth_municipality"] = birth_place
        if birth_province:
            subject["birth_province"] = birth_province
    if parsed.get("registered_office") or raw.get("sede"):
        subject["registered_office"] = parsed.get("registered_office") or squeeze(raw.get("sede"))

    # a personal codice fiscale states the sex; it wins over a name-parsing guess ("nato"/"nata" once gave men an "F")
    gender = gender_from_codice_fiscale(identifier) or squeeze(raw.get("sesso")).upper()[:1] or parsed.get("sex", "")
    if gender in {"M", "F"} and kind != "legal_entity":
        subject["gender"] = gender
    birth_code = birth_code_from_codice_fiscale(identifier)
    if birth_code:
        subject["birth_municipality_code"] = birth_code
    if kind or birth_date or birth_place:
        subject["subject_type"] = kind or ("person" if birth_date else "unknown")
    if subject.get("subject_type") == "person" and "last_name" not in subject and birth_date:
        last, first = split_person_name(subject.get("display_name"))
        if last:
            subject["last_name"], subject["first_name"] = last, first

    # --- right -----------------------------------------------------------------------------------------------
    diritti = raw.get("DirittiReali") if isinstance(raw.get("DirittiReali"), dict) else {}
    titolarita = parse_titolarita(raw.get("Titolarità") or raw.get("Titolarita") or raw.get("titolarita"))
    if diritti:
        right["right_code"] = squeeze(diritti.get("CodiceDiritto")) or None
        right["right_type"] = squeeze(diritti.get("Descrizione")) or None
        right["right_type"] = clean_right_description(diritti.get("Descrizione")) or None
        right["ownership_share"] = clean_quota(diritti.get("Quota")) or None
        period = parse_right_period(diritti.get("FineDiritto"), as_of)
        right["start_date"], right["end_date"] = period["start"] or None, period["end"] or None
    else:
        right.update(titolarita)
        right.pop("note", None)
        quota = squeeze(raw.get("Quota") or raw.get("quota"))
        if quota:
            right["ownership_share"] = quota
    return (
        {key: value for key, value in subject.items() if value not in (None, "")},
        {key: value for key, value in right.items() if value not in (None, "")},
    )


def workflow_columns(row: dict) -> dict:
    """A subject-list row with the columns the workflow executors read (``aecs4u_workflow._normalize_property``).

    The executors expect ``Provincia`` / ``Comune`` / ``Foglio`` / ``Particella`` (+ ``Sub``, ``Tipo``);
    the owner → immobili list gives ``provincia_nome``, ``Ubicazione`` (comune + indirizzo), ``Foglio`` as ``RA/103``
    and ``Catasto``. Added only where missing; ``Foglio`` becomes the plain number (the portal's value is kept as
    ``Foglio_portale``). Rows that are not immobili (no foglio/particella) are returned unchanged.
    """
    if not (row.get("Foglio") and row.get("Particella")):
        return row
    radio = parse_vis_imm_sel(row.get("visImmSel"))
    out = dict(row)
    section, sheet = split_foglio(row["Foglio"])
    if section or sheet != row["Foglio"]:
        out["Foglio_portale"] = row["Foglio"]
        out["Foglio"] = sheet
    out.setdefault("Provincia", squeeze(row.get("provincia_nome")) or squeeze(row.get("provincia")))
    out.setdefault(
        "Comune", parse_ubicazione(row.get("Ubicazione")).get("municipality") or radio.get("municipality", "")
    )
    if not out.get("Tipo"):
        out["Tipo"] = squeeze(row.get("Catasto")) or radio.get("catasto", "")
    # no "Sezione": the executors pass it to the sezione dropdown, but the RA of RA/103 is a sezione *urbana*
    return out


# ---------------------------------------------------------------------------------------------------------
# Visura XML cells (the XML spells names and periods differently from the HTML tables)
# ---------------------------------------------------------------------------------------------------------

_XML_PLACE = re.compile(
    r";\s*(?:Comune\s+(?:(?P<sex>Nat[oa])\s+a\s+)?)?(?P<place>[^;()]+?)\s*\((?P<prov>[A-Za-z]{2,3})\)\s*$"
)
_XML_DATE_END = re.compile(r"\s*(?P<date>\d{2}/\d{2}/\d{4})\s*$")
_XML_PARTIAL_DATE = re.compile(r"\s*(?P<partial>/\d{1,2}/\d{1,2}/)\s*il\s*$")


def _unescape(text: str) -> str:
    import html

    for _ in range(2):  # the portal escapes some names twice (``&amp;amp;``)
        if "&" not in text:
            break
        text = html.unescape(text)
    return text


def parse_xml_nominativo(value: Any) -> dict[str, str]:
    """Split the ``Nominativo`` of a visura XML.

    * ``ROSSI MARIO 04/07/1974; Comune PALERMO (PA)`` → name, birth_date, birth_place, birth_province;
    * ``ROSSI MARIA /0/26/ il ; Comune Nata a MILANO (MI)`` → name, partial birth date, sex F, place. The partial date
      is *not* month/year: the portal prints the tens digit of the month (1 for October-December, else 0) and the
      **day** of birth (checked against the codice fiscale of 26 owners in one visura: 26 of 26); month and year are
      lost, ``birth_date_from_codice_fiscale`` recovers them;
    * ``MONTE DI PIETA'; Comune PALERMO (PA)`` (no date) → name, registered_office;
    * ``ROSSI Anna ; Bianchi`` → name, note (the text after the first ``;``).
    """
    text = squeeze(_unescape(squeeze(value)))
    if not text:
        return {}
    out: dict[str, str] = {}
    head = text
    place = _XML_PLACE.search(text)
    if place:
        head = text[: place.start()]
        place_text = f"{place.group('place').strip()} ({place.group('prov').upper()})"
        sex = place.group("sex")
        if sex:
            out["sex"] = "F" if sex.lower() == "nata" else "M"
    else:
        place_text = ""
    head = head.strip()
    date = _XML_DATE_END.search(head)
    partial = _XML_PARTIAL_DATE.search(head)
    if date:
        out["birth_date"] = date.group("date")
        head = head[: date.start()]
    elif partial:
        out["birth_date_partial"] = partial.group("partial")
        head = head[: partial.start()]
    name, _, note = head.partition(";")
    out["name"] = squeeze(name)
    if squeeze(note):
        out["note"] = squeeze(note)
    if place_text:
        if out.get("birth_date") or out.get("birth_date_partial") or out.get("sex"):
            out["birth_place"] = place_text
        else:
            out["registered_office"] = place_text
    return out


def parse_right_period(value: Any, as_of: str = "") -> dict[str, Any]:
    """``dal 01/09/2012 al 10/10/2026`` / ``dall'impianto al 29/03/1983`` → a period with its flags.

    ``as_of`` is the visura's reference date (DD/MM/YYYY): an end equal to it means the right is still held
    (``ongoing``), not that it ended on that day. A start after the end (the right is listed as of the unit's
    creation but ended earlier) is reported as ``inverted`` with the start dropped.
    """
    text = squeeze(value)
    start, end = parse_period(text)
    from_origin = "dall'impianto" in text.lower() or "dall’impianto" in text.lower()
    ongoing = bool(end) and bool(as_of) and end == as_of
    inverted = False
    if start and end and _to_date(start) and _to_date(end) and _to_date(start) > _to_date(end):
        inverted = True
        start = ""
    return {
        "start": start,
        "end": "" if ongoing else end,
        "from_origin": from_origin,
        "ongoing": ongoing,
        "inverted": inverted,
        "raw": text,
    }


def _to_date(value: str):
    from datetime import datetime

    try:
        return datetime.strptime(value, "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def clean_quota(value: Any) -> str:
    """``" per 2/9"`` → ``2/9``; ``"per 1/1"`` → ``1/1``."""
    return re.sub(r"^\s*per\s+", "", squeeze(value), flags=re.IGNORECASE)


def clean_right_description(value: Any) -> str:
    """Normalize portal rights, including its apostrophe spelling for accented final vowels."""
    text = re.sub(r"\s+per$", "", squeeze(value), flags=re.IGNORECASE)
    accents = {"a": "à", "e": "è", "i": "ì", "o": "ò", "u": "ù", "A": "À", "E": "È", "I": "Ì", "O": "Ò", "U": "Ù"}
    return re.sub(r"(?<=\w)([aeiouAEIOU])'(?=$|[\s),.;:])", lambda match: accents[match.group(1)], text)


# ---------------------------------------------------------------------------------------------------------
# Typed values: the database stores dates, shares and amounts as real types (see docs/database_design.md)
# ---------------------------------------------------------------------------------------------------------

_IT_DATE = re.compile(r"^\s*(\d{2})/(\d{2})/(\d{4})\s*$")
_ISO_DATE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})(?!\d)")
_COMPACT_DATE = re.compile(r"^\s*(\d{4})(\d{2})(\d{2})\s*$")
_FRACTION = re.compile(r"^\s*(\d{1,9})\s*/\s*(\d{1,9})\s*$")
_PERCENT = re.compile(r"^\s*(\d{1,3})\s*%\s*$")
_ITALIAN_AMOUNT = re.compile(r"\d[\d.]*(?:,\d+)?")
_PLAIN_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_CATEGORY_LONG = re.compile(r"^\s*([A-Z])\s*/\s*(\d+)")
_CATEGORY_SHORT = re.compile(r"^\s*([A-Z])0*(\d+)\s*$")


def parse_it_date(value: Any) -> date | None:
    """``dd/mm/yyyy``, ``yyyy-mm-dd`` (a time after it is ignored) or ``yyyymmdd`` → date; None for anything else."""
    text = str(value if value is not None else "")
    for pattern, order in ((_IT_DATE, (3, 2, 1)), (_ISO_DATE, (1, 2, 3)), (_COMPACT_DATE, (1, 2, 3))):
        found = pattern.match(text)
        if found:
            try:
                return date(*(int(found.group(i)) for i in order))
            except ValueError:
                return None
    return None


_IT_TIMESTAMP = re.compile(r"^\s*(\d{2})/(\d{2})/(\d{4})[ T]+(\d{2}):(\d{2}):(\d{2})\s*$")
_ROME = ZoneInfo("Europe/Rome")


def parse_it_datetime(value: Any) -> datetime | None:
    """``dd/mm/yyyy hh:mm:ss`` (Italian local time) → aware datetime; a bare date means midnight; None otherwise."""
    text = str(value if value is not None else "").replace("\xa0", " ")
    found = _IT_TIMESTAMP.match(text)
    try:
        if found:
            day, month, year, hour, minute, second = (int(part) for part in found.groups())
            return datetime(year, month, day, hour, minute, second, tzinfo=_ROME)
    except ValueError:
        return None
    day_only = parse_it_date(text)
    return datetime(day_only.year, day_only.month, day_only.day, tzinfo=_ROME) if day_only else None


def format_it_date(value: date | None) -> str:
    """Date → ``dd/mm/yyyy`` (empty string for None), the form the portal and the pages use."""
    return value.strftime("%d/%m/%Y") if value else ""


def parse_share(value: Any) -> tuple[int, int] | None:
    """``1/2`` → (1, 2); ``500/1000`` → (1, 2) (lowest terms); ``50%`` → (1, 2); None when it is not a share."""
    text = str(value if value is not None else "")
    found = _FRACTION.match(text)
    if found:
        numerator, denominator = int(found.group(1)), int(found.group(2))
    else:
        percent = _PERCENT.match(text)
        if not percent:
            return None
        numerator, denominator = int(percent.group(1)), 100
    if denominator == 0:
        return None
    divisor = math.gcd(numerator, denominator) or 1
    return numerator // divisor, denominator // divisor


def format_share(numerator: int | None, denominator: int | None) -> str:
    """(1, 2) → ``1/2``; empty string when there is no share."""
    return f"{numerator}/{denominator}" if numerator is not None and denominator else ""


def parse_amount_it(value: Any) -> Decimal | None:
    """Money as the portal prints it: ``R.Euro:1.704,31`` → 1704.31 (point = thousands, comma = decimals)."""
    found = _ITALIAN_AMOUNT.search(squeeze(value))
    if not found:
        return None
    try:
        return Decimal(found.group(0).replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None


def format_amount_it(value: Decimal | float | int | None) -> str | None:
    """1704.31 → ``1704,31`` (the form ``clean_amount`` used to store); None for None."""
    if value is None:
        return None
    return f"{Decimal(str(value)):f}".replace(".", ",")


def parse_consistency(value: Any) -> tuple[Decimal | None, str | None]:
    """``11 vani`` → (11, 'VANI'); ``254 m2`` → (254, 'MQ'); ``12 mc`` → (12, 'MC'); a bare number has no unit."""
    text = squeeze(value)
    found = _PLAIN_NUMBER.search(text)
    number = Decimal(found.group(0).replace(",", ".")) if found else None
    lowered = text.lower()
    if re.search(r"\bvan[io]\b", lowered):
        unit = "VANI"
    elif re.search(r"m\s*(?:2|²)|mq", lowered):
        unit = "MQ"
    elif re.search(r"mc|m\s*3", lowered):
        unit = "MC"
    else:
        unit = None
    return number, unit


def format_consistency(value: Decimal | None, unit: str | None) -> str | None:
    """(11, 'VANI') → ``11 vani``; (254, 'MQ') → ``254 m2``; the inverse of ``parse_consistency`` for display."""
    if value is None:
        return None
    number = f"{value:f}".rstrip("0").rstrip(".") if "." in f"{value:f}" else f"{value:f}"
    suffix = {"VANI": " vani", "MQ": " m2", "MC": " mc"}.get(unit or "", "")
    return number.replace(".", ",") + suffix if unit == "VANI" else number + suffix


def normalize_category(value: Any) -> tuple[str | None, str | None]:
    """``A02`` / ``A/2`` / ``A/2: ABITAZIONI DI TIPO CIVILE`` → (``A/2``, description or None)."""
    text = squeeze(value)
    found = _CATEGORY_LONG.match(text)
    if found:
        description = text.split(":", 1)[1].strip() if ":" in text else ""
        return f"{found.group(1)}/{int(found.group(2))}", description or None
    short = _CATEGORY_SHORT.match(text)
    if short:
        return f"{short.group(1)}/{int(short.group(2))}", None
    return None, None


def normalize_class(value: Any) -> str | None:
    """Cadastral class without leading zeros: ``01`` → ``1``; ``U`` stays; empty → None."""
    text = squeeze(value)
    if not text:
        return None
    return (text.lstrip("0") or None) if text.isdigit() else text


# -- Ispezione ipotecaria: "Elenco sintetico delle formalità" ---------------------------------------------------------

_FORMALITY_HEAD = re.compile(
    r"^(\d+)\s+(TRASCRIZIONE|ISCRIZIONE|ANNOTAZIONE) (A FAVORE E CONTRO|A FAVORE|CONTRO) del (\d{2}/\d{2}/\d{4})"
    r" - Registro Particolare (\d+) Registro Generale (\d+)$"
)
_FORMALITY_OFFICIAL = re.compile(r"^Pubblico ufficiale (.+?) Repertorio (\S+) del (\d{2}/\d{2}/\d{4})$")
_FORMALITY_RELATED = re.compile(r"^\d+ - (\w+) n\. (\d+) del (\d{2}/\d{2}/\d{4}) \((.+)\)$")
_FORMALITY_END = ("Documenti in formato elaborabile", "Formato documento")
_CANCELLATION = re.compile(r"\b(cancellazione|cancellata|cancellato|cancellate|cancellati)\b", re.IGNORECASE)
_INSPECTION_NUMBER_DATE = re.compile(r"\bn\.?\s*(T1?\s*\d+)\s+del\s+(\d{2}/\d{2}/\d{4})\b", re.IGNORECASE)


def _iso_date(value: str) -> str:
    return f"{value[6:10]}-{value[3:5]}-{value[0:2]}"


def parse_formalita_list(text: Any, selection_values: Any = ()) -> list[dict[str, Any]]:
    """The visible text of the SISTER page *Elenco delle note* → one dict per formalità, in the page's order.

    Each entry of the list is a heading (``1 TRASCRIZIONE A FAVORE del 29/12/2011 - Registro Particolare 15128 Registro
    Generale 23828``) followed by the public official with repertorio, the act, the place, the availability line and,
    optionally, *Documenti successivi correlati* (the annotations). ``selection_values`` are the values of the page's
    ``noteSelezionate`` checkboxes, in order: each is attached as ``portal_selection_value`` to the entry whose register
    numbers it contains, and ignored when the two lists do not line up. Dates are ISO strings.
    """
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw in str(text or "").splitlines():
        line = squeeze(raw)
        if not line:
            continue
        head = _FORMALITY_HEAD.match(line)
        if head:
            current = {
                "numero": int(head[1]),
                "tipo": head[2],
                "verso": head[3],
                "data_formalita": _iso_date(head[4]),
                "registro_particolare": head[5],
                "registro_generale": head[6],
                "nota_disponibile_elettronica": False,
                "presenza_titolo_telematico": False,
                "documenti_correlati": [],
            }
            entries.append(current)
            continue
        if current is None:
            continue
        if line.startswith(_FORMALITY_END):
            break
        official = _FORMALITY_OFFICIAL.match(line)
        related = _FORMALITY_RELATED.match(line)
        if official:
            current.update(
                pubblico_ufficiale=official[1], repertorio=official[2], data_repertorio=_iso_date(official[3])
            )
        elif line.startswith("Immobili siti in "):
            current["immobili"] = line.removeprefix("Immobili siti in ")
        elif line.startswith("Nota disponibile"):
            current["nota_disponibile_elettronica"] = "formato elettronico" in line
            current["presenza_titolo_telematico"] = "Presenza titolo telematico" in line
        elif related:
            current["documenti_correlati"].append(
                {"tipo": related[1], "numero": related[2], "data": _iso_date(related[3]), "descrizione": related[4]}
            )
        elif line.startswith("Documenti successivi correlati"):
            continue
        elif "causale" not in current and "pubblico_ufficiale" in current and "immobili" not in current:
            current["causale"] = line
    values = [str(value) for value in selection_values or ()]
    if len(values) == len(entries):
        for entry, value in zip(entries, values):
            if f"-{entry['registro_particolare']}-0-{entry['registro_generale']}-" in value:
                entry["portal_selection_value"] = value
    return entries


def parse_mortgage_inspection_page(
    text: Any,
    selection_values: Any = (),
    *,
    subject_fiscal_code: str,
    office: str,
    scope: str = "office",
    requester_fiscal_code: str | None = None,
    motivation: str | None = None,
) -> dict[str, Any] | None:
    """Normalize the accepted inspection result and its formalità from the visible SISTER page.

    An inspection identity is emitted only when the portal page shows both its T number and date. The caller must keep
    an accepted action without these fields in the flow for manual review rather than inventing an identity.
    """
    page_text = str(text or "")
    identity = _INSPECTION_NUMBER_DATE.search(page_text)
    if identity is None:
        return None
    number = squeeze(identity.group(1)).upper()
    digits = re.fullmatch(r"T1\s+(\d+)", number) or re.fullmatch(r"T\s*(\d+)", number)
    if digits is None:
        return None
    inspection_date = _iso_date(identity.group(2))
    formalities = parse_formalita_list(page_text, selection_values)
    annotations_count = sum(len(item.get("documenti_correlati") or []) for item in formalities)
    inspection = {
        "number": f"T {digits.group(1)}",
        "date": inspection_date,
        "office": squeeze(office),
        "scope": scope,
        "subject_tax_code": squeeze(subject_fiscal_code).upper(),
        "requester_tax_code": squeeze(requester_fiscal_code).upper() if requester_fiscal_code else None,
        "motivation": squeeze(motivation) if motivation else None,
        "formalities_count": len(formalities),
        "annotations_count": annotations_count,
    }
    return {
        "portal_capture": {"inspection": inspection},
        "formalities": formalities,
        "total_results": len(formalities),
    }


def is_cancellation_annotation(value: Any) -> bool:
    """Return whether an annotation description explicitly identifies a cancellation."""
    normalized = unicodedata.normalize("NFKD", squeeze(value)).casefold()
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    return bool(_CANCELLATION.search(normalized))
