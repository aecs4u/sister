"""Direct PostgreSQL and migration commands."""

import typer

from . import _runtime
from ._runtime import console, project_root, run_db

db_app = typer.Typer(
    name="db",
    help="Gestione del database (migrate, status, backfill, prices, price-set)",
    no_args_is_help=True,
)


def _alembic_config():
    """Build Alembic configuration from the owning checkout, including editable installs."""
    from alembic.config import Config

    return Config(project_root() / "alembic.ini")


@db_app.command("migrate")
def db_migrate():
    """Esegue le migrazioni Alembic in sospeso."""
    from alembic import command

    command.upgrade(_alembic_config(), "head")
    if _runtime.json_output_enabled():
        _runtime.emit_data({"status": "migrated"})
    else:
        console.print("[green]Migrazioni applicate.[/green]")


@db_app.command("init", hidden=True)
def db_init():
    """Deprecated alias for ``db migrate``."""
    typer.echo("`sister db init` è deprecato; usa `sister db migrate`.", err=True)
    return db_migrate()


async def _migration_status() -> dict:
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from .. import database

    config = _alembic_config()
    heads = ScriptDirectory.from_config(config).get_heads()
    async with database._get_engine().connect() as connection:
        current = await connection.run_sync(
            lambda sync_connection: list(
                MigrationContext.configure(
                    sync_connection,
                    opts={"version_table_schema": database.DATABASE_SCHEMA},
                ).get_current_heads()
            )
        )
    expected = database.DATABASE_REVISION
    behind = set(current) != set(heads) or expected not in current
    return {
        "current": current,
        "heads": heads,
        "database_revision": expected,
        "revision_matches": expected in current,
        "behind": behind,
    }


@db_app.command("status")
def db_status():
    """Mostra revisione applicata, testa Alembic e revisione attesa."""
    try:
        result = _runtime.run_db(_migration_status, initialize=False)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - report database setup/connection failures without a traceback
        console.print(f"[red]Stato del database non disponibile: {exc}[/red]")
        raise typer.Exit(3) from None

    current = ", ".join(result["current"]) or "none"
    heads = ", ".join(result["heads"]) or "none"
    state = "indietro" if result["behind"] else "aggiornato"
    console.print(f"DATABASE_REVISION: {result['database_revision']}")
    console.print(f"Applicate: {current} | Teste: {heads} | {state}")
    _runtime.emit_data(result)
    if result["behind"]:
        raise typer.Exit(1)


@db_app.command("backfill")
def db_backfill(
    what: str = typer.Argument(
        "all",
        help="projections (risultati -> immobili/intestati), xml (documenti -> tabelle tipizzate), "
        "holdings (riepilogo immobili/valori per soggetto), names (nomi dei soggetti noti solo per codice), "
        "history (storico delle proprieta'), mortgage-searches (ispezioni ipotecarie persona fisica), "
        "mortgage-notes (note di trascrizione/iscrizione estratte dai PDF delle ispezioni), "
        "mortgage-inspection-summaries (elenchi sintetici Ocular) o all",
    ),
    force: bool = typer.Option(False, "--force", help="Rielabora anche i documenti gia' popolati"),
    limit: int = typer.Option(0, "--limit", help="Massimo di righe da elaborare (0 = tutte)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Conta i candidati senza scriverli"),
    contains: str = typer.Option(
        "",
        "--contains",
        help="projections: solo le risposte il cui JSON contiene questo testo (es. immobili_intestatari)",
    ),
):
    """Riempie le tabelle strutturate dai dati gia' salvati (JSON delle risposte e XML dei documenti)."""
    from .. import database, xml_ingest

    if what not in {
        "all",
        "projections",
        "xml",
        "holdings",
        "names",
        "history",
        "mortgage-searches",
        "mortgage-notes",
        "mortgage-inspection-summaries",
    }:
        raise typer.BadParameter(
            "usa projections, xml, holdings, names, history, mortgage-searches, mortgage-notes, "
            "mortgage-inspection-summaries o all"
        )
    if dry_run and what not in {"mortgage-notes", "mortgage-inspection-summaries"}:
        raise typer.BadParameter("--dry-run e' disponibile solo per mortgage-notes e mortgage-inspection-summaries")

    async def _run():
        import getpass
        from datetime import datetime, timezone

        started = datetime.now(timezone.utc)
        result: dict = {}
        try:
            if what in {"all", "projections"}:
                result["projections"] = await database.backfill_projections(
                    limit=limit or None, contains=contains or None
                )
                console.print(f"Risposte: {result['projections']}")
            if what in {"all", "mortgage-searches"}:
                result["mortgage_searches"] = await database.backfill_mortgage_searches(limit=limit or None)
                console.print(f"Ispezioni ipotecarie: {result['mortgage_searches']}")
            if what in {"all", "mortgage-notes"}:
                from ..mortgage_note_projection import backfill_mortgage_notes

                result["mortgage_notes"] = await backfill_mortgage_notes(
                    force=force, limit=limit or None, dry_run=dry_run
                )
                console.print(f"Note ipotecarie: {result['mortgage_notes']}")
            if what in {"all", "mortgage-inspection-summaries"}:
                from ..mortgage_inspection_summary import backfill_inspection_summaries

                result["mortgage_inspection_summaries"] = await backfill_inspection_summaries(
                    force=force, limit=limit or None, dry_run=dry_run
                )
                console.print(f"Riepiloghi ispezioni ipotecarie: {result['mortgage_inspection_summaries']}")
            if what in {"all", "xml"}:
                result["xml"] = await xml_ingest.backfill_documents(force=force, limit=limit or None)
                console.print(f"Documenti XML: {result['xml']}")
            if what in {"all", "names"}:
                result["names"] = await database.backfill_subject_names()
                console.print(f"Nomi dei soggetti: {result['names']}")
            if what in {"all", "history"}:
                result["history"] = await database.backfill_ownership_history()
                console.print(f"Storico proprieta': {result['history']}")
            if what in {"all", "holdings"}:
                result["holdings"] = await database.refresh_subject_holdings()
                console.print(f"Riepiloghi per soggetto: {result['holdings']}")
        except Exception as exc:  # noqa: BLE001
            if not dry_run:
                await database.record_activity(
                    "db.backfill",
                    actor=getpass.getuser(),
                    source="cli",
                    status="error",
                    params={"what": what, "force": force, "limit": limit},
                    result=result,
                    error=str(exc) or exc.__class__.__name__,
                    started_at=started,
                )
            raise
        if not dry_run:
            await database.record_activity(
                "db.backfill",
                actor=getpass.getuser(),
                source="cli",
                params={"what": what, "force": force, "limit": limit},
                result=result,
                started_at=started,
            )
        return result

    result = run_db(_run)
    if _runtime.json_output_enabled():
        _runtime.emit_data(result)


@db_app.command("prices")
def db_prices():
    """Elenca il listino (tabella ``price``): l'unica fonte dei prezzi."""
    from .. import prices

    async def _load():
        await prices.refresh()
        return [
            {
                "code": r.code,
                "category": r.category,
                "label": r.label,
                "amount_eur": None if r.amount_eur is None else str(r.amount_eur),
                "credits": None if r.credit_price is None else str(r.credit_price),
                "base_eur": None if r.base_eur is None else str(r.base_eur),
                "uplift_pct": None if r.uplift_pct is None else str(r.uplift_pct),
                "measured_on": r.measured_on.isoformat() if r.measured_on else None,
            }
            for r in sorted(prices.snapshot().values(), key=lambda r: (r.category, r.code))
        ]

    rows = run_db(_load)
    for row in rows:
        console.print(
            f"{row['code']:<36} {row['amount_eur'] or '-':>10} EUR  {row['credits'] or '-':>7} crediti  {row['label']}"
        )
    _runtime.emit_data(rows)


@db_app.command("price-set")
def db_price_set(
    code: str = typer.Argument(
        ..., help="Codice: document, subject:person, subject:company, query:/visura/..., ade:note"
    ),
    amount: str = typer.Option(None, "--amount", help="Prezzo al cliente in euro"),
    credits: str = typer.Option(None, "--credits", help="Prezzo in crediti (100 per euro)"),
    base: str = typer.Option(None, "--base", help="Costo base (equivalente OpenAPI) in euro"),
    uplift: str = typer.Option(None, "--uplift", help="Ricarico in percentuale sul costo base (22 = IVA)"),
    stripe_price: str = typer.Option(None, "--stripe-price", help="ID del prezzo Stripe"),
    label: str = typer.Option(None, "--label", help="Nome mostrato (obbligatorio per un nuovo codice)"),
    measured_on: str = typer.Option(None, "--measured-on", help="Data di rilevazione AAAA-MM-GG (tariffe AdE)"),
    inactive: bool = typer.Option(False, "--inactive", help="Disattiva il prezzo"),
):
    """Crea o aggiorna un prezzo; con --base e --uplift senza --amount il prezzo è calcolato."""
    from datetime import date
    from decimal import Decimal, InvalidOperation

    from .. import prices
    from ..db_models import Price

    category = {"document": "document", "subject": "subject", "query": "query", "ade": "ade_fee"}.get(
        code.split(":", 1)[0]
    )
    if category is None:
        console.print("[red]Codice non valido: usa document, subject:..., query:... o ade:...[/red]")
        raise typer.Exit(2)

    def _decimal(value, name):
        if value is None:
            return None
        try:
            number = Decimal(value)
        except InvalidOperation:
            console.print(f"[red]{name} non è un numero: {value}[/red]")
            raise typer.Exit(2) from None
        if not number.is_finite() or number < 0:
            console.print(f"[red]{name} deve essere zero o positivo[/red]")
            raise typer.Exit(2)
        return number

    async def _apply():
        from sqlalchemy import select

        from ..database import _get_session_factory

        async with _get_session_factory()() as session:
            row = (await session.execute(select(Price).where(Price.code == code))).scalars().first()
        if row is None and not label:
            console.print("[red]Un nuovo codice richiede --label[/red]")
            raise typer.Exit(2)
        amount_eur = _decimal(amount, "--amount")
        base_eur = _decimal(base, "--base") if base is not None else (row.base_eur if row else None)
        uplift_pct = _decimal(uplift, "--uplift") if uplift is not None else (row.uplift_pct if row else None)
        if amount_eur is None and (base is not None or uplift is not None):
            amount_eur = None  # recomputed by upsert from base and uplift
        elif amount_eur is None and row is not None:
            amount_eur = row.amount_eur
        await prices.upsert(
            code,
            category=category,
            label=label or row.label,
            amount_eur=amount_eur,
            credits=_decimal(credits, "--credits") if credits is not None else (row.credits if row else None),
            base_eur=base_eur,
            uplift_pct=uplift_pct,
            stripe_price_id=stripe_price if stripe_price is not None else (row.stripe_price_id if row else None),
            description=row.description if row else None,
            source=row.source if row else "sister db price-set",
            measured_on=date.fromisoformat(measured_on) if measured_on else (row.measured_on if row else None),
            is_active=not inactive,
            updated_by="cli",
        )
        return prices.get(code)

    record = run_db(_apply)
    if record is None:
        console.print(f"[yellow]{code} salvato ma non attivo.[/yellow]")
    else:
        console.print(
            f"[green]{record.code}: {record.amount_label or '-'} / {record.credit_price or '-'} crediti[/green]"
        )
    _runtime.emit_data({"code": code, "saved": True})
