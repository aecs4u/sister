"""Alembic migration environment for sister."""

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from aecs4u_auth.users.models import User as AuthUser  # noqa: F401
from sqlalchemy import engine_from_config, event, pool
from sqlalchemy.engine import make_url
from sqlmodel import SQLModel

from alembic import context

# Add project root to path so sister package is importable
project_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(project_root))
from sister.environment import load_environment  # noqa: E402

load_environment()

# Import all models to register them with SQLModel.metadata
from sister.cadastral import (  # noqa: F401, E402
    CadastralInspection,
    CadastralLegalEntitySearchEntity,
    CadastralLegalEntitySearchGeoSummary,
    CadastralLegalEntitySearchParameter,
    CadastralLegalEntitySearchProperty,
    CadastralLocationParameters,
    CadastralPropertyProperty,
    CadastralProspectOwner,
    CadastralProspectProperty,
    CadastralQuery,
)
from sister.database_config import database_dsn_setting, get_database_dsn  # noqa: E402
from sister.google_drive_oauth import UserGoogleDriveToken  # noqa: F401, E402
from sister.db_models import (  # noqa: F401, E402
    ActivityAction,
    ActivityLog,
    ActivityLogAttribute,
    ActivityLogPayload,
    AdeChargeAllocation,
    AdeLedgerEntry,
    AdeReceipt,
    AdeReceiptLine,
    AdeStatementImport,
    AdeStatementRow,
    CalculationSnapshot,
    CalculationSnapshotPayload,
    CadastralCategory,
    CadastralParcelCoordinate,
    CadastralUnit,
    ConservatoriaMunicipality,
    ConservatoriaOffice,
    ConservatoriaSection,
    Court,
    CourtMunicipality,
    Document,
    DocumentContent,
    DocumentExtraction,
    DocumentExtractionPayload,
    DocumentFavorite,
    DocumentType,
    FeedbackConfig,
    FeedbackUnsubscribe,
    LandQuality,
    LandRegistryOffice,
    MortgageInspection,
    MortgageInspectionParty,
    MortgageInspectionProperty,
    MortgageInspectionSummary,
    MortgageInspectionSummaryFormality,
    MortgageInspectionSummarySubject,
    MortgageInspectionSummarySuccessiveFormality,
    MortgageInspectionSummaryUpdatePeriod,
    MortgageLienType,
    MortgageNoteType,
    MortgagePaidAction,
    MortgagePartyQuality,
    MortgageSearch,
    MortgageSearchAnnotation,
    MortgageSearchCharge,
    MortgageSearchFlow,
    MortgageSearchFormality,
    MortgageSearchRequest,
    MortgageTitleType,
    OwnershipRight,
    PageVisit,
    PageVisitError,
    PageVisitFormElement,
    PagoPAPaymentHistory,
    Property,
    PropertyActualSize,
    PropertyAsset,
    PropertyOmiOverride,
    PropertyOmiSelection,
    Request,
    RequestPayload,
    RequestResult,
    RequestTag,
    RequestType,
    RequestTypeTag,
    ResultOwner,
    RightKind,
    Subject,
    SubjectAccess,
    SubjectFavorite,
    SubjectHolding,
    SubjectHoldingProvince,
    SubjectNote,
    SubjectProfile,
    SubjectPurchase,
    SubjectTag,
    ValuationCase,
    ValuationCaseAsset,
    ValuationCaseAssetRight,
    ValuationCaseScenario,
    ValuationCaseScenarioPayload,
    TerritoryProvince,
    WalletGiftCoupon,
    WalletGiftCouponRedemption,
)
from sister.visura_xml_models import (  # noqa: F401, E402
    BuildingUnit,
    BuildingUnitRelatedParcel,
    DocumentAddress,
    DocumentSubject,
    DocumentXmlAttribute,
    DocumentXmlNode,
    LandParcel,
    LandParcelClassification,
    MutationOwner,
    OwnershipMutation,
    PropertyGroup,
)

config = context.config

# Alembic and the application use the same PostgreSQL connection setting.
database_dsn = get_database_dsn(required=True)
url = make_url(database_dsn)
if url.get_backend_name() != "postgresql":
    raise RuntimeError(f"{database_dsn_setting()} must use PostgreSQL; other database backends are unsupported")
if url.drivername in {
    "postgres",
    "postgresql",
    "postgresql+asyncpg",
    "postgresql+psycopg2",
    "postgresql+psycopg_async",
}:
    url = url.set(drivername="postgresql+psycopg")
# ConfigParser treats '%' specially, including in URL-encoded passwords.
config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = SQLModel.metadata
SISTER_SCHEMA = os.getenv("DATABASE_SCHEMA", "sister")


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=SISTER_SCHEMA,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    def set_search_path(connection) -> None:
        quoted_schema = connection.dialect.identifier_preparer.quote_schema(SISTER_SCHEMA)
        connection.exec_driver_sql(f"SET LOCAL search_path TO {quoted_schema}, public")

    event.listen(connectable, "begin", set_search_path)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            sister_schema=SISTER_SCHEMA,
            istat_schema=os.getenv("DATABASE_ISTAT_SCHEMA", SISTER_SCHEMA),
            version_table_schema=SISTER_SCHEMA,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
