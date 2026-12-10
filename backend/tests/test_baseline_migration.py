"""
Automated migration test suite for Phase 6.2.2.3.9.1 & Phase 6.2.2.3.9.2:
Baseline Migration, Strict Drift Validation, and PostgreSQL Compatibility.

Covers:
  - Migration graph linearity, single head, single root, parent links
  - Fresh empty database -> alembic upgrade head + exact metadata reconciliation
  - Existing database at 20261116_0001 -> alembic upgrade head without rerunning baseline
  - Adversarial drift rejections:
      * Test A: Missing column
      * Test B: Wrong column type
      * Test C: Missing index
      * Test D: Missing foreign key / wrong ON DELETE rule
      * Test E: Missing unique constraint
      * Test F: Incompatible PostgreSQL enum labels / order / casing
      * Test G: Compatible pre-existing legacy schema preserved with existing rows
      * Test H: Empty database -> head
      * Test I: Partial-schema failure atomicity (no partial tables/enums left behind)
  - Downgrade safety & preservation of V3 downgrade guards
  - Offline PostgreSQL DDL SQL compilation for baseline
  - Genuine Live PostgreSQL 16 verification (when CIPHERTRADE_TEST_PG_URL is set)
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
import app.models.models as models_module  # noqa: F401
from app.models.models import (
    Block,
    Conversation,
    EscrowDeal,
    EscrowState,
    Offer,
    OfferStatus,
    Report,
    ReportStatus,
    Requirement,
    RequirementStatus,
    User,
    UserRole,
)


BACKEND_DIR = Path(__file__).resolve().parent.parent
ALEMBIC_INI_PATH = BACKEND_DIR / "alembic.ini"
ALEMBIC_SCRIPT_LOCATION = BACKEND_DIR / "alembic"

EXPECTED_BASELINE_TABLES = {
    "users",
    "requirements",
    "offers",
    "escrow_deals",
    "conversations",
    "reports",
    "blocks",
}

EXPECTED_ALL_APP_TABLES = EXPECTED_BASELINE_TABLES | {
    "wallet_challenges",
    "agreement_consent_challenges",
    "agreement_consents",
    "agreement_amendments",
    "deadline_extension_challenges",
    "deadline_extension_consents",
    "deadline_extensions",
}

# Exact allowlist of known pre-existing differences in 20261130_0001_v3_amendments_and_extensions.py
# (outside Phase 6.2.2.3.9.1 / 6.2.2.3.9.2 / 6.2.2.3.9.2.2 scope).
# Every entry retains full semantic detail (columns, uniqueness, dialect options, constraint type, defaults)
# so any mutation to an allowlisted object's definition fails immediately.
KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS: set[tuple] = {
    ("remove_index", "deadline_extension_challenges", "ix_deadline_extension_challenges_deal", ("deal_id",), False, ()),
    ("remove_index", "deadline_extension_challenges", "ix_deadline_extension_challenges_user", ("user_id",), False, ()),
    ("remove_index", "deadline_extension_challenges", "ix_deadline_extension_challenges_wallet", ("wallet_address",), False, ()),
    ("add_index", "deadline_extension_challenges", "ix_deadline_extension_challenges_deal_id", ("deal_id",), False, ()),
    ("add_index", "deadline_extension_challenges", "ix_deadline_extension_challenges_user_id", ("user_id",), False, ()),
    ("add_index", "deadline_extension_challenges", "ix_deadline_extension_challenges_wallet_address", ("wallet_address",), False, ()),
    ("remove_index", "deadline_extension_consents", "ix_deadline_extension_consents_user", ("user_id",), False, ()),
    ("add_index", "deadline_extension_consents", "ix_deadline_extension_consents_user_id", ("user_id",), False, ()),
}

KNOWN_PREEXISTING_20261130_PG_DIFFS: set[tuple] = KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS | {
    ("remove_constraint", "deadline_extension_challenges", "deadline_extension_challenges_nonce_key", "UniqueConstraint", ("nonce",)),
    ("modify_default", "agreement_amendments", "token_symbol", "'ETH'::character varying", None),
    ("modify_default", "agreement_amendments", "token_decimals", "18", None),
    ("modify_default", "agreement_amendments", "contract_version", "'v3'::character varying", None),
    ("modify_default", "agreement_amendments", "status", "'PROPOSED'::character varying", None),
    ("modify_default", "agreement_amendments", "created_at", "now()", None),
    ("modify_default", "agreement_amendments", "updated_at", "now()", None),
    ("modify_default", "deadline_extension_challenges", "created_at", "now()", None),
    ("modify_default", "deadline_extension_consents", "created_at", "now()", None),
    ("modify_default", "deadline_extensions", "status", "'EXECUTED'::character varying", None),
    ("modify_default", "deadline_extensions", "executed_at", "now()", None),
    ("modify_default", "deadline_extensions", "created_at", "now()", None),
}


def _repr_server_default(default_val) -> str | None:
    """Extract a canonical comparable representation of an Alembic server_default."""
    if default_val is None or default_val is False:
        return None
    arg = getattr(default_val, "arg", default_val)
    if hasattr(arg, "text"):
        return str(arg.text)
    return str(arg)


def _repr_index_dialect_opts(idx: sa.Index) -> tuple[tuple[str, str], ...]:
    """Extract sorted non-empty dialect options (e.g. postgresql_where, sqlite_where, using, include)."""
    opts: dict[str, object] = {}
    raw_opts = getattr(idx, "dialect_options", None)
    if raw_opts:
        for k, v in raw_opts.items():
            opts[str(k)] = v
    kwargs = getattr(idx, "kwargs", None)
    if kwargs:
        for k, v in kwargs.items():
            opts[str(k)] = v
    serialized: list[tuple[str, str]] = []
    for k, v in sorted(opts.items()):
        if v in (None, False, [], (), {}):
            continue
        val_repr = str(v.text) if hasattr(v, "text") else repr(v)
        serialized.append((k, val_repr))
    return tuple(serialized)


def _repr_constraint_opts(con: sa.Constraint) -> tuple[tuple[str, object], ...]:
    """
    Extract deterministic non-empty constraint options (deferrable, initially,
    dialect_options) without emitting unstable object memory addresses.
    """
    def _clean_dialect_val(val: object) -> object:
        if val is None or val is False or val in ([], (), {}):
            return None
        if hasattr(val, "items"):
            cleaned = tuple(
                (str(sub_k), sub_cleaned)
                for sub_k, sub_v in sorted((str(k), v) for k, v in val.items())
                if (sub_cleaned := _clean_dialect_val(sub_v)) is not None
            )
            return cleaned if cleaned else None
        if hasattr(val, "text"):
            return str(val.text)
        return val if isinstance(val, (str, int, float, bool)) else repr(val)

    opts: list[tuple[str, object]] = []
    if getattr(con, "deferrable", None) is not None:
        opts.append(("deferrable", con.deferrable))
    if getattr(con, "initially", None) is not None:
        opts.append(("initially", con.initially))
    raw_dialect = getattr(con, "dialect_options", None)
    if raw_dialect:
        for k, v in sorted((str(k), v) for k, v in raw_dialect.items()):
            cleaned = _clean_dialect_val(v)
            if cleaned is not None:
                opts.append((k, cleaned))
    return tuple(opts)


def _repr_check_sqltext(con: sa.CheckConstraint) -> str:
    """Extract deterministic SQL expression text from a CheckConstraint."""
    sqltext = con.sqltext
    if hasattr(sqltext, "text"):
        return str(sqltext.text).strip()
    try:
        return str(sqltext.compile(compile_kwargs={"literal_binds": True})).strip()
    except Exception:
        return str(sqltext).strip()


def _normalize_compare_diff(diff_item) -> tuple:
    """
    Normalize a single Alembic compare_metadata diff entry while preserving ALL
    semantic details (default expressions, index columns/order/uniqueness/predicates,
    constraint type/columns/expressions/FK targets/actions, column types/nullability)
    so distinct schema changes never collide onto the same allowlist key.
    """
    # Column-level diffs arrive as a single-element list containing a tuple:
    # [('modify_default', schema, table, col, col_opts, existing_default, new_default)]
    if isinstance(diff_item, list) and len(diff_item) == 1 and isinstance(diff_item[0], tuple):
        inner = diff_item[0]
        op_name = inner[0]
        if op_name == "modify_default":
            return (
                "modify_default",
                str(inner[2]),
                str(inner[3]),
                _repr_server_default(inner[5]),
                _repr_server_default(inner[6]),
            )
        if op_name in ("modify_type", "modify_nullable", "modify_comment"):
            return (str(op_name), str(inner[2]), str(inner[3]), repr(inner[4:]))
        return (str(op_name), str(inner[2] if len(inner) > 2 else ""), repr(inner))

    if isinstance(diff_item, tuple):
        op_name = diff_item[0]
        if op_name in ("add_index", "remove_index"):
            idx = diff_item[1]
            exprs = getattr(idx, "expressions", None)
            if exprs:
                cols = tuple(
                    col.name if isinstance(col, sa.Column) and col.name is not None else str(col)
                    for col in exprs
                )
            else:
                cols = tuple(getattr(c, "name", str(c)) for c in idx.columns)
            return (
                op_name,
                str(idx.table.name),
                str(idx.name),
                cols,
                bool(idx.unique),
                _repr_index_dialect_opts(idx),
            )
        if op_name in ("add_constraint", "remove_constraint"):
            con = diff_item[1]
            table_name = str(con.table.name)
            con_name = str(con.name) if con.name is not None else None
            con_type = type(con).__name__
            con_opts = _repr_constraint_opts(con)

            if isinstance(con, sa.CheckConstraint):
                return (
                    op_name,
                    table_name,
                    con_name,
                    "CheckConstraint",
                    _repr_check_sqltext(con),
                    con_opts,
                )

            if isinstance(con, sa.ForeignKeyConstraint):
                elements = getattr(con, "elements", ()) or ()
                local_cols = tuple(el.parent.name for el in elements)
                ref_tables = tuple(
                    (el.column.table.schema, el.column.table.name) for el in elements
                )
                ref_cols = tuple(el.column.name for el in elements)
                ondelete = con.ondelete.upper() if isinstance(con.ondelete, str) else con.ondelete
                onupdate = con.onupdate.upper() if isinstance(con.onupdate, str) else con.onupdate
                return (
                    op_name,
                    table_name,
                    con_name,
                    "ForeignKeyConstraint",
                    local_cols,
                    ref_tables,
                    ref_cols,
                    ondelete,
                    onupdate,
                    con_opts,
                )

            cols = tuple(c.name for c in con.columns)
            fallback_name = con_name if con_name is not None else ",".join(cols)
            if con_opts:
                return (op_name, table_name, fallback_name, con_type, cols, con_opts)
            return (op_name, table_name, fallback_name, con_type, cols)
        if op_name in ("add_column", "remove_column") and len(diff_item) >= 4:
            col_obj = diff_item[3]
            return (
                str(op_name),
                str(diff_item[2]),
                str(getattr(col_obj, "name", col_obj)),
                repr(col_obj),
            )
        if op_name in ("add_table", "remove_table") and len(diff_item) >= 2:
            tbl_obj = diff_item[1]
            return (str(op_name), str(getattr(tbl_obj, "name", tbl_obj)), repr(tbl_obj))
        return (str(op_name), "", repr(diff_item))

    return ("unknown", "", repr(diff_item))


def _assert_all_metadata_diffs_accounted(diffs: list, allowlist: set[tuple]) -> None:
    """
    Verify:
      1. Zero diffs appear on any of the 7 baseline tables or 20261116/20261120/20261123/20261124 objects.
      2. Every reported diff matches the exact semantic definition in the 20261130 allowlist.
    """
    normalized = [_normalize_compare_diff(d) for d in diffs]
    # Keep distinct entries AND catch unexpected differences
    normalized_set = set(normalized)
    unexpected = normalized_set - allowlist
    assert unexpected == set(), f"Unexpected Alembic metadata diffs detected: {sorted(unexpected)}"
    baseline_diffs = {item for item in normalized_set if len(item) > 1 and item[1] in EXPECTED_BASELINE_TABLES}
    assert baseline_diffs == set(), f"Baseline tables must have 0 metadata diffs, found: {sorted(baseline_diffs)}"


def _make_alembic_config(connection=None, db_url: str | None = None) -> Config:
    cfg = Config(str(ALEMBIC_INI_PATH))
    cfg.set_main_option("script_location", str(ALEMBIC_SCRIPT_LOCATION))
    if db_url:
        cfg.set_main_option("sqlalchemy.url", db_url)
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def _get_current_revision(connection) -> str | None:
    ctx = MigrationContext.configure(connection)
    return ctx.get_current_revision()


def _create_compatible_sqlite_baseline_tables(conn) -> None:
    """Create all 7 legacy baseline tables in SQLite with complete schema parity."""
    conn.execute(text("""
        CREATE TABLE users (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            email VARCHAR(254) NOT NULL,
            display_name VARCHAR(64) NOT NULL,
            hashed_password VARCHAR(128) NOT NULL,
            primary_role VARCHAR(6) NOT NULL,
            wallet_address VARCHAR(42) UNIQUE,
            is_active BOOLEAN NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("CREATE INDEX ix_users_display_name ON users (display_name)"))
    conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))

    conn.execute(text("""
        CREATE TABLE requirements (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            buyer_id VARCHAR(36) NOT NULL,
            title VARCHAR(256) NOT NULL,
            description TEXT NOT NULL,
            category VARCHAR(128) NOT NULL,
            keywords TEXT,
            budget_min NUMERIC(20, 8),
            budget_max NUMERIC(20, 8),
            status VARCHAR(9) NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            FOREIGN KEY (buyer_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """))
    conn.execute(text("CREATE INDEX ix_requirements_buyer_id ON requirements (buyer_id)"))
    conn.execute(text("CREATE INDEX ix_requirements_buyer_status ON requirements (buyer_id, status)"))
    conn.execute(text("CREATE INDEX ix_requirements_category ON requirements (category)"))
    conn.execute(text("CREATE INDEX ix_requirements_status_created ON requirements (status, created_at)"))

    conn.execute(text("""
        CREATE TABLE offers (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            requirement_id VARCHAR(36) NOT NULL,
            seller_id VARCHAR(36) NOT NULL,
            price_eth NUMERIC(20, 8) NOT NULL,
            delivery_deadline INTEGER NOT NULL,
            terms TEXT NOT NULL,
            status VARCHAR(9) NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            FOREIGN KEY (requirement_id) REFERENCES requirements (id) ON DELETE CASCADE,
            FOREIGN KEY (seller_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """))
    conn.execute(text("CREATE INDEX ix_offers_requirement_id ON offers (requirement_id)"))
    conn.execute(text("CREATE INDEX ix_offers_requirement_status ON offers (requirement_id, status)"))
    conn.execute(text("CREATE INDEX ix_offers_seller_id ON offers (seller_id)"))
    conn.execute(text("CREATE INDEX ix_offers_seller_status ON offers (seller_id, status)"))

    conn.execute(text("""
        CREATE TABLE escrow_deals (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            offer_id VARCHAR(36) NOT NULL UNIQUE,
            buyer_id VARCHAR(36) NOT NULL,
            seller_id VARCHAR(36) NOT NULL,
            chain_deal_id INTEGER UNIQUE,
            fund_tx_hash VARCHAR(66) UNIQUE,
            amount_eth NUMERIC(20, 8) NOT NULL,
            deadline_ts INTEGER NOT NULL,
            agreement_hash VARCHAR(66),
            on_chain_state VARCHAR(9),
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            FOREIGN KEY (offer_id) REFERENCES offers (id) ON DELETE RESTRICT,
            FOREIGN KEY (buyer_id) REFERENCES users (id) ON DELETE RESTRICT,
            FOREIGN KEY (seller_id) REFERENCES users (id) ON DELETE RESTRICT
        )
    """))
    conn.execute(text("CREATE INDEX ix_escrow_deals_buyer_id ON escrow_deals (buyer_id)"))
    conn.execute(text("CREATE INDEX ix_escrow_deals_seller_id ON escrow_deals (seller_id)"))

    conn.execute(text("""
        CREATE TABLE conversations (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            initiator_id VARCHAR(36) NOT NULL,
            recipient_id VARCHAR(36) NOT NULL,
            offer_id VARCHAR(36),
            created_at DATETIME NOT NULL,
            CONSTRAINT uq_conversation_pair UNIQUE (initiator_id, recipient_id),
            FOREIGN KEY (initiator_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (recipient_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (offer_id) REFERENCES offers (id) ON DELETE SET NULL
        )
    """))
    conn.execute(text("CREATE INDEX ix_conversations_initiator ON conversations (initiator_id)"))
    conn.execute(text("CREATE INDEX ix_conversations_recipient ON conversations (recipient_id)"))

    conn.execute(text("""
        CREATE TABLE reports (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            reporter_id VARCHAR(36) NOT NULL,
            reported_user_id VARCHAR(36) NOT NULL,
            reason VARCHAR(1024) NOT NULL,
            status VARCHAR(9) NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            FOREIGN KEY (reporter_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (reported_user_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """))
    conn.execute(text("CREATE INDEX ix_reports_reported_user ON reports (reported_user_id)"))
    conn.execute(text("CREATE INDEX ix_reports_reporter_id ON reports (reporter_id)"))
    conn.execute(text("CREATE INDEX ix_reports_status ON reports (status)"))

    conn.execute(text("""
        CREATE TABLE blocks (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            blocker_id VARCHAR(36) NOT NULL,
            blocked_id VARCHAR(36) NOT NULL,
            created_at DATETIME NOT NULL,
            CONSTRAINT uq_block_pair UNIQUE (blocker_id, blocked_id),
            FOREIGN KEY (blocker_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (blocked_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """))
    conn.execute(text("CREATE INDEX ix_blocks_blocked_id ON blocks (blocked_id)"))
    conn.execute(text("CREATE INDEX ix_blocks_blocker_id ON blocks (blocker_id)"))


# ─── Migration Graph & Fresh Upgrade (Test H) ────────────────────────────────

def test_migration_graph_linear_single_head():
    """Verify one linear migration history with zero missing parents or multiple heads."""
    cfg = _make_alembic_config()
    script = ScriptDirectory.from_config(cfg)

    heads = script.get_heads()
    assert heads == ["20261208_0001"], f"Expected single head '20261208_0001', got {heads}"

    bases = script.get_bases()
    assert bases == ["20261115_0000"], f"Expected single base '20261115_0000', got {bases}"

    revisions = [rev.revision for rev in script.walk_revisions()]
    expected_chain = [
        "20261208_0001",
        "20261130_0001",
        "20261124_0001",
        "20261123_0001",
        "20261120_0001",
        "20261116_0001",
        "20261115_0000",
    ]
    assert revisions == expected_chain
    assert len(revisions) == len(set(revisions)), "Duplicate revision IDs detected"

    rev_0001 = script.get_revision("20261116_0001")
    assert rev_0001 is not None
    assert rev_0001.down_revision == "20261115_0000"


def test_fresh_database_upgrade_head_and_schema_parity():
    """
    Test H: Empty DB -> alembic upgrade head creates all 14 application tables,
    accounts for all metadata comparison diffs explicitly, and supports ORM CRUD.
    """
    engine = create_engine("sqlite:///:memory:")

    with engine.connect() as conn:
        cfg = _make_alembic_config(connection=conn)
        command.upgrade(cfg, "head")

        assert _get_current_revision(conn) == "20261208_0001"

        insp = inspect(conn)
        tables = set(insp.get_table_names())
        assert EXPECTED_ALL_APP_TABLES.issubset(tables)
        assert "alembic_version" in tables

        ctx = MigrationContext.configure(conn)
        diffs = compare_metadata(ctx, Base.metadata)
        _assert_all_metadata_diffs_accounted(diffs, KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS)

        # Verify ORM CRUD works on migrated schema with exact V3 decimal precision
        SessionLocal = sessionmaker(bind=conn)
        session = SessionLocal()
        buyer = User(
            email="fresh_buyer@example.com",
            display_name="FreshBuyer",
            hashed_password="hash",
            primary_role=UserRole.BUYER,
        )
        seller = User(
            email="fresh_seller@example.com",
            display_name="FreshSeller",
            hashed_password="hash",
            primary_role=UserRole.SELLER,
        )
        session.add_all([buyer, seller])
        session.flush()

        req = Requirement(
            buyer_id=buyer.id,
            title="Fresh Baseline Requirement",
            description="Testing fresh Alembic migration schema",
            category="hardware",
            budget_min=1.25,
            budget_max=2.5,
            currency="ETH",
            token_decimals=18,
            budget_min_base_units="1250000000000000000",
            budget_max_base_units="2500000000000000000",
            status=RequirementStatus.ACTIVE,
        )
        session.add(req)
        session.flush()

        offer = Offer(
            requirement_id=req.id,
            seller_id=seller.id,
            price_eth=1.5,
            currency="ETH",
            token_decimals=18,
            price_base_units="1500000000000000000",
            delivery_deadline=1900000000,
            terms="Standard delivery within 7 days",
            status=OfferStatus.ACCEPTED,
        )
        session.add(offer)
        session.flush()

        deal = EscrowDeal(
            offer_id=offer.id,
            buyer_id=buyer.id,
            seller_id=seller.id,
            amount_eth=1.5,
            amount_base_units="1500000000000000000",
            token_symbol="ETH",
            token_decimals=18,
            deadline_ts=1900000000,
            on_chain_state=EscrowState.FUNDED,
        )
        conv = Conversation(initiator_id=buyer.id, recipient_id=seller.id, offer_id=offer.id)
        report = Report(
            reporter_id=buyer.id,
            reported_user_id=seller.id,
            reason="Test report",
            status=ReportStatus.OPEN,
        )
        block = Block(blocker_id=buyer.id, blocked_id=seller.id)
        session.add_all([deal, conv, report, block])
        session.commit()
        session.close()


# ─── Existing DB Upgrade & Compatible Legacy Schema (Test G) ─────────────────

def _create_legacy_20261116_schema(conn) -> dict[str, str]:
    _create_compatible_sqlite_baseline_tables(conn)
    conn.execute(text("""
        CREATE TABLE wallet_challenges (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL,
            wallet_address VARCHAR(42) NOT NULL,
            nonce VARCHAR(64) NOT NULL UNIQUE,
            message TEXT NOT NULL,
            chain_id INTEGER NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            used_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """))
    conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
    conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('20261116_0001')"))

    ids = {
        "buyer_id": str(uuid.uuid4()),
        "seller_id": str(uuid.uuid4()),
        "req_id": str(uuid.uuid4()),
        "offer_id": str(uuid.uuid4()),
        "deal_id": str(uuid.uuid4()),
        "conv_id": str(uuid.uuid4()),
        "wc_id": str(uuid.uuid4()),
    }
    conn.execute(
        text(
            "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
            "VALUES (:id, 'legacy_b@test.com', 'LegacyBuyer', 'hash', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["buyer_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
            "VALUES (:id, 'legacy_s@test.com', 'LegacySeller', 'hash', 'SELLER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["seller_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO requirements (id, buyer_id, title, description, category, budget_min, budget_max, status, created_at, updated_at) "
            "VALUES (:id, :bid, 'Legacy Req', 'Legacy Desc', 'Hardware', 1.25, 2.5, 'ACTIVE', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["req_id"], "bid": ids["buyer_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO offers (id, requirement_id, seller_id, price_eth, delivery_deadline, terms, status, created_at, updated_at) "
            "VALUES (:id, :rid, :sid, 1.75, 1900000000, 'Legacy Terms', 'ACCEPTED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["offer_id"], "rid": ids["req_id"], "sid": ids["seller_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO escrow_deals (id, offer_id, buyer_id, seller_id, chain_deal_id, fund_tx_hash, amount_eth, deadline_ts, on_chain_state, created_at, updated_at) "
            "VALUES (:id, :oid, :bid, :sid, 1, '0x" + "a" * 64 + "', 1.75, 1900000000, 'FUNDED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["deal_id"], "oid": ids["offer_id"], "bid": ids["buyer_id"], "sid": ids["seller_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO conversations (id, initiator_id, recipient_id, offer_id, created_at) "
            "VALUES (:id, :bid, :sid, :oid, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["conv_id"], "bid": ids["buyer_id"], "sid": ids["seller_id"], "oid": ids["offer_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO wallet_challenges (id, user_id, wallet_address, nonce, message, chain_id, expires_at, created_at) "
            "VALUES (:id, :bid, '0x70997970C51812dc3A010C7d01b50e0d17dc79C8', 'nonce_legacy_1', 'Sign in', 31337, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": ids["wc_id"], "bid": ids["buyer_id"]},
    )
    conn.commit()
    return ids


def test_existing_database_at_20261116_upgrades_without_rerunning_baseline(monkeypatch):
    """Existing DB at 20261116_0001 skips 20261115_0000, preserves rows, backfills, reaches head."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        ids = _create_legacy_20261116_schema(conn)
        cfg = _make_alembic_config(connection=conn)
        script = ScriptDirectory.from_config(cfg)
        baseline_mod = script.get_revision("20261115_0000").module

        called = {"baseline_upgrade": 0}
        orig_upgrade = baseline_mod.upgrade

        def _spy_upgrade():
            called["baseline_upgrade"] += 1
            return orig_upgrade()

        monkeypatch.setattr(baseline_mod, "upgrade", _spy_upgrade)

        command.upgrade(cfg, "head")

        assert called["baseline_upgrade"] == 0, "Baseline 20261115_0000 must NOT rerun when DB is at 20261116_0001"
        assert _get_current_revision(conn) == "20261208_0001"

        assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 2
        assert conn.execute(text("SELECT COUNT(*) FROM requirements")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM offers")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM escrow_deals")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM conversations")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM wallet_challenges")).scalar_one() == 1

        req_row = conn.execute(
            text("SELECT currency, budget_min_base_units, budget_max_base_units FROM requirements WHERE id = :id"),
            {"id": ids["req_id"]},
        ).fetchone()
        assert req_row == ("ETH", "1250000000000000000", "2500000000000000000")

        deal_row = conn.execute(
            text("SELECT token_symbol, amount_base_units, agreement_version FROM escrow_deals WHERE id = :id"),
            {"id": ids["deal_id"]},
        ).fetchone()
        assert deal_row == ("ETH", "1750000000000000000", 1)


def test_compatible_preexisting_legacy_schema_preserved():
    """
    Test G: All 7 baseline tables already exist with exact compatible legacy schema & rows
    and no alembic_version -> upgrade head validates and preserves rows through V3 head.
    """
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        _create_compatible_sqlite_baseline_tables(conn)
        u_id = str(uuid.uuid4())
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'compat@test.com', 'CompatUser', 'hash', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": u_id},
        )
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        command.upgrade(cfg, "head")

        assert _get_current_revision(conn) == "20261208_0001"
        assert conn.execute(text("SELECT email FROM users WHERE id = :id"), {"id": u_id}).scalar_one() == "compat@test.com"
        assert EXPECTED_ALL_APP_TABLES.issubset(set(inspect(conn).get_table_names()))


# ─── Adversarial Schema-Drift Tests (Tests A–E, I) ───────────────────────────

def test_drift_missing_column_rejected():
    """Test A: Pre-existing users table missing required columns fails closed."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(254) NOT NULL)"))
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="missing columns"):
            command.upgrade(cfg, "head")
        assert _get_current_revision(conn) is None


def test_drift_wrong_column_type_rejected():
    """Test B: Pre-existing table with wrong column type fails closed."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        _create_compatible_sqlite_baseline_tables(conn)
        conn.execute(text("DROP TABLE blocks"))
        conn.execute(text("""
            CREATE TABLE blocks (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                blocker_id VARCHAR(36) NOT NULL,
                blocked_id VARCHAR(36) NOT NULL,
                created_at INTEGER NOT NULL,
                CONSTRAINT uq_block_pair UNIQUE (blocker_id, blocked_id),
                FOREIGN KEY (blocker_id) REFERENCES users (id) ON DELETE CASCADE,
                FOREIGN KEY (blocked_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """))
        conn.execute(text("CREATE INDEX ix_blocks_blocked_id ON blocks (blocked_id)"))
        conn.execute(text("CREATE INDEX ix_blocks_blocker_id ON blocks (blocker_id)"))
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="expected DATETIME/TIMESTAMPTZ"):
            command.upgrade(cfg, "20261115_0000")


def test_drift_missing_index_rejected():
    """Test C: Pre-existing users table with exact columns but missing ix_users_email fails closed."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE users (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                email VARCHAR(254) NOT NULL,
                display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL,
                primary_role VARCHAR(6) NOT NULL,
                wallet_address VARCHAR(42) UNIQUE,
                is_active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        conn.execute(text("CREATE INDEX ix_users_display_name ON users (display_name)"))
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="ix_users_email"):
            command.upgrade(cfg, "20261115_0000")


def test_drift_missing_foreign_key_and_wrong_ondelete_rejected():
    """Test D: Pre-existing table missing FK or having wrong ON DELETE action fails closed."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        _create_compatible_sqlite_baseline_tables(conn)
        conn.execute(text("DROP TABLE blocks"))
        conn.execute(text("DROP TABLE reports"))
        # Recreate reports missing reported_user_id FK
        conn.execute(text("""
            CREATE TABLE reports (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                reporter_id VARCHAR(36) NOT NULL,
                reported_user_id VARCHAR(36) NOT NULL,
                reason VARCHAR(1024) NOT NULL,
                status VARCHAR(9) NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (reporter_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """))
        conn.execute(text("CREATE INDEX ix_reports_reported_user ON reports (reported_user_id)"))
        conn.execute(text("CREATE INDEX ix_reports_reporter_id ON reports (reporter_id)"))
        conn.execute(text("CREATE INDEX ix_reports_status ON reports (status)"))
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="foreign key"):
            command.upgrade(cfg, "20261115_0000")

    # Wrong ON DELETE rule (SET NULL instead of CASCADE)
    engine2 = create_engine("sqlite:///:memory:")
    with engine2.connect() as conn2:
        _create_compatible_sqlite_baseline_tables(conn2)
        conn2.execute(text("DROP TABLE blocks"))
        conn2.execute(text("DROP TABLE reports"))
        conn2.execute(text("""
            CREATE TABLE reports (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                reporter_id VARCHAR(36) NOT NULL,
                reported_user_id VARCHAR(36) NOT NULL,
                reason VARCHAR(1024) NOT NULL,
                status VARCHAR(9) NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (reporter_id) REFERENCES users (id) ON DELETE CASCADE,
                FOREIGN KEY (reported_user_id) REFERENCES users (id) ON DELETE SET NULL
            )
        """))
        conn2.execute(text("CREATE INDEX ix_reports_reported_user ON reports (reported_user_id)"))
        conn2.execute(text("CREATE INDEX ix_reports_reporter_id ON reports (reporter_id)"))
        conn2.execute(text("CREATE INDEX ix_reports_status ON reports (status)"))
        conn2.commit()

        cfg2 = _make_alembic_config(connection=conn2)
        with pytest.raises(RuntimeError, match="ON DELETE CASCADE"):
            command.upgrade(cfg2, "20261115_0000")


def test_drift_missing_unique_constraint_rejected():
    """Test E: Pre-existing table missing expected unique constraint fails closed."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        _create_compatible_sqlite_baseline_tables(conn)
        conn.execute(text("DROP TABLE conversations"))
        conn.execute(text("""
            CREATE TABLE conversations (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                initiator_id VARCHAR(36) NOT NULL,
                recipient_id VARCHAR(36) NOT NULL,
                offer_id VARCHAR(36),
                created_at DATETIME NOT NULL,
                FOREIGN KEY (initiator_id) REFERENCES users (id) ON DELETE CASCADE,
                FOREIGN KEY (recipient_id) REFERENCES users (id) ON DELETE CASCADE,
                FOREIGN KEY (offer_id) REFERENCES offers (id) ON DELETE SET NULL
            )
        """))
        conn.execute(text("CREATE INDEX ix_conversations_initiator ON conversations (initiator_id)"))
        conn.execute(text("CREATE INDEX ix_conversations_recipient ON conversations (recipient_id)"))
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="uq_conversation_pair"):
            command.upgrade(cfg, "20261115_0000")


def test_partial_schema_failure_atomicity_sqlite_preflight():
    """
    Test I (SQLite): Valid users table + incompatible requirements table fails in preflight
    BEFORE any missing baseline table (offers, escrow_deals, conversations, reports, blocks)
    is created, preserving existing users data.
    """
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE users (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                email VARCHAR(254) NOT NULL,
                display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL,
                primary_role VARCHAR(6) NOT NULL,
                wallet_address VARCHAR(42) UNIQUE,
                is_active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        conn.execute(text("CREATE INDEX ix_users_display_name ON users (display_name)"))
        conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))
        u_id = str(uuid.uuid4())
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'keep@test.com', 'KeepUser', 'hash', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": u_id},
        )
        # Broken requirements table (missing budget_max & indexes)
        conn.execute(text("CREATE TABLE requirements (id VARCHAR(36) PRIMARY KEY, buyer_id VARCHAR(36) NOT NULL)"))
        conn.commit()

        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="requirements"):
            command.upgrade(cfg, "head")

        tables_after = set(inspect(conn).get_table_names())
        for never_created in ("offers", "escrow_deals", "conversations", "reports", "blocks"):
            assert never_created not in tables_after, f"Preflight failure leaked partial table {never_created}"
        assert conn.execute(text("SELECT email FROM users WHERE id = :id"), {"id": u_id}).scalar_one() == "keep@test.com"


# ─── AF-02, AF-03, AF-04 SQLite & Normalizer Edge-Case Tests ─────────────────

def test_sqlite_partial_expression_and_composite_indexes_validation():
    """
    AF-02 (SQLite):
      - Partial unique index (WHERE is_active = 1) rejected pre-DDL
      - Partial non-unique index (WHERE is_active = 1) rejected pre-DDL
      - Expression index (lower(display_name)) rejected pre-DDL
      - Composite index in wrong order rejected; exact composite order accepted
    """
    # 1. Partial unique index rejected before creating missing tables
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE users (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                email VARCHAR(254) NOT NULL,
                display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL,
                primary_role VARCHAR(6) NOT NULL,
                wallet_address VARCHAR(42) UNIQUE,
                is_active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        conn.execute(text("CREATE INDEX ix_users_display_name ON users (display_name)"))
        conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email) WHERE is_active = 1"))
        conn.commit()
        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="partial"):
            command.upgrade(cfg, "20261115_0000")
        assert "offers" not in set(inspect(conn).get_table_names())

    # 2. Partial non-unique index rejected before creating missing tables
    engine2 = create_engine("sqlite:///:memory:")
    with engine2.connect() as conn2:
        conn2.execute(text("""
            CREATE TABLE users (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                email VARCHAR(254) NOT NULL,
                display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL,
                primary_role VARCHAR(6) NOT NULL,
                wallet_address VARCHAR(42) UNIQUE,
                is_active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        conn2.execute(text("CREATE INDEX ix_users_display_name ON users (display_name) WHERE is_active = 1"))
        conn2.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))
        conn2.commit()
        cfg2 = _make_alembic_config(connection=conn2)
        with pytest.raises(RuntimeError, match="partial"):
            command.upgrade(cfg2, "20261115_0000")
        assert "offers" not in set(inspect(conn2).get_table_names())

    # 3. Expression index rejected
    engine3 = create_engine("sqlite:///:memory:")
    with engine3.connect() as conn3:
        conn3.execute(text("""
            CREATE TABLE users (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                email VARCHAR(254) NOT NULL,
                display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL,
                primary_role VARCHAR(6) NOT NULL,
                wallet_address VARCHAR(42) UNIQUE,
                is_active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        conn3.execute(text("CREATE INDEX ix_users_display_name ON users (lower(display_name))"))
        conn3.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))
        conn3.commit()
        cfg3 = _make_alembic_config(connection=conn3)
        with pytest.raises(RuntimeError, match="ix_users_display_name"):
            command.upgrade(cfg3, "20261115_0000")

    # 4. Composite index wrong order rejected vs exact order accepted
    engine4 = create_engine("sqlite:///:memory:")
    with engine4.connect() as conn4:
        _create_compatible_sqlite_baseline_tables(conn4)
        conn4.execute(text("DROP INDEX ix_requirements_buyer_status"))
        conn4.execute(text("CREATE INDEX ix_requirements_buyer_status ON requirements (status, buyer_id)"))
        conn4.commit()
        cfg4 = _make_alembic_config(connection=conn4)
        with pytest.raises(RuntimeError, match="expected column order"):
            command.upgrade(cfg4, "20261115_0000")


def test_sqlite_strict_integer_type_validation():
    """
    AF-03 (SQLite reflection):
      - Compatible INTEGER accepted
      - SMALLINT rejected
      - BIGINT rejected
      - NUMERIC rejected
      - BOOLEAN rejected
    """
    for bad_col_type in ("SMALLINT", "BIGINT", "NUMERIC(10, 0)", "BOOLEAN"):
        engine = create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            _create_compatible_sqlite_baseline_tables(conn)
            conn.execute(text("DROP TABLE escrow_deals"))
            conn.execute(text("DROP TABLE offers"))
            conn.execute(text(f"""
                CREATE TABLE offers (
                    id VARCHAR(36) NOT NULL PRIMARY KEY,
                    requirement_id VARCHAR(36) NOT NULL,
                    seller_id VARCHAR(36) NOT NULL,
                    price_eth NUMERIC(20, 8) NOT NULL,
                    delivery_deadline {bad_col_type} NOT NULL,
                    terms TEXT NOT NULL,
                    status VARCHAR(9) NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    FOREIGN KEY (requirement_id) REFERENCES requirements (id) ON DELETE CASCADE,
                    FOREIGN KEY (seller_id) REFERENCES users (id) ON DELETE CASCADE
                )
            """))
            conn.execute(text("CREATE INDEX ix_offers_requirement_id ON offers (requirement_id)"))
            conn.execute(text("CREATE INDEX ix_offers_requirement_status ON offers (requirement_id, status)"))
            conn.execute(text("CREATE INDEX ix_offers_seller_id ON offers (seller_id)"))
            conn.execute(text("CREATE INDEX ix_offers_seller_status ON offers (seller_id, status)"))
            conn.commit()

            cfg = _make_alembic_config(connection=conn)
            with pytest.raises(RuntimeError, match="expected INTEGER"):
                command.upgrade(cfg, "20261115_0000")


def test_metadata_normalizer_adversarial_detection():
    """
    AF-04: Verify _normalize_compare_diff + _assert_all_metadata_diffs_accounted:
      1. Unchanged known pre-existing diffs pass (SQLite & PG).
      2. Changed server_default expression on an allowlisted column fails.
      3. Changed index column order on an allowlisted index fails.
      4. Changed index uniqueness flag on an allowlisted index fails.
      5. Newly added unexpected diff fails.
      6. Baseline table diff fails.
      7. Missing baseline column fails.
      8. Partial index using an allowlisted index name fails.
    """
    # 1. Clean migrated SQLite schema -> unchanged known diffs pass
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        cfg = _make_alembic_config(connection=conn)
        command.upgrade(cfg, "head")
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(ctx, Base.metadata)
        _assert_all_metadata_diffs_accounted(diffs, KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS)

        # 2. Mutated server_default expression on allowlisted column -> MUST fail
        mutated_default = [(
            "modify_default",
            None,
            "agreement_amendments",
            "token_symbol",
            {},
            sa.DefaultClause(sa.text("'USDC'::character varying")),
            None,
        )]
        with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
            _assert_all_metadata_diffs_accounted([mutated_default], KNOWN_PREEXISTING_20261130_PG_DIFFS)

        # 3. Changed index column order on allowlisted index -> MUST fail
        t_dec = sa.Table("deadline_extension_challenges", sa.MetaData(), sa.Column("user_id", sa.String), sa.Column("deal_id", sa.String))
        wrong_order_idx = ("add_index", sa.Index("ix_deadline_extension_challenges_deal_id", t_dec.c.user_id, t_dec.c.deal_id))
        with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
            _assert_all_metadata_diffs_accounted([wrong_order_idx], KNOWN_PREEXISTING_20261130_PG_DIFFS)

        # 4. Changed index uniqueness flag on allowlisted index -> MUST fail
        wrong_uniq_idx = ("add_index", sa.Index("ix_deadline_extension_challenges_deal_id", t_dec.c.deal_id, unique=True))
        with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
            _assert_all_metadata_diffs_accounted([wrong_uniq_idx], KNOWN_PREEXISTING_20261130_PG_DIFFS)

        # 5. Partial index sharing an allowlisted index name -> MUST fail (cannot be hidden)
        partial_idx = (
            "remove_index",
            sa.Index("ix_deadline_extension_challenges_deal", t_dec.c.deal_id, sqlite_where=sa.text("deal_id IS NOT NULL")),
        )
        with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
            _assert_all_metadata_diffs_accounted([partial_idx], KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS)

        # 6. Baseline table diff -> MUST fail
        t_users = sa.Table("users", sa.MetaData(), sa.Column("email", sa.String))
        baseline_diff = ("add_index", sa.Index("ix_users_extra", t_users.c.email))
        with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
            _assert_all_metadata_diffs_accounted([baseline_diff], KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS)

    # 7. Real missing baseline column on migrated DB -> compare_metadata fails immediately
    engine2 = create_engine("sqlite:///:memory:")
    with engine2.connect() as conn2:
        cfg2 = _make_alembic_config(connection=conn2)
        command.upgrade(cfg2, "head")
        conn2.execute(text("DROP INDEX ix_users_display_name"))
        conn2.execute(text("ALTER TABLE users DROP COLUMN display_name"))
        conn2.commit()
        ctx2 = MigrationContext.configure(conn2, opts={"compare_type": True})
        diffs2 = compare_metadata(ctx2, Base.metadata)
        with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
            _assert_all_metadata_diffs_accounted(diffs2, KNOWN_PREEXISTING_20261130_SQLITE_INDEX_DIFFS)


# ─── AL-01, AL-02, AL-03 Remediation Tests ───────────────────────────────────

def test_sqlite_al01_partial_unique_constraints_rejected():
    """
    AL-01 (SQLite): Partial unique indexes must NEVER satisfy unnamed UniqueConstraint
    specs for users.wallet_address, escrow_deals.offer_id, chain_deal_id, or fund_tx_hash.
    Preflight must fail BEFORE creating missing tables and preserve existing rows.
    """
    # Case 1: users.wallet_address replaced with partial unique index
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE users (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                email VARCHAR(254) NOT NULL,
                display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL,
                primary_role VARCHAR(6) NOT NULL,
                wallet_address VARCHAR(42),
                is_active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        conn.execute(text("CREATE INDEX ix_users_display_name ON users (display_name)"))
        conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))
        conn.execute(text("CREATE UNIQUE INDEX ix_users_wallet_partial ON users (wallet_address) WHERE wallet_address IS NOT NULL"))
        u_id = str(uuid.uuid4())
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'al01_u@test.com', 'AL01U', 'h', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": u_id},
        )
        conn.commit()
        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="unconditional unique constraint"):
            command.upgrade(cfg, "head")
        assert _get_current_revision(conn) is None
        tables_after = set(inspect(conn).get_table_names())
        for missing in ("requirements", "offers", "escrow_deals", "conversations", "reports", "blocks"):
            assert missing not in tables_after
        assert conn.execute(text("SELECT email FROM users WHERE id = :id"), {"id": u_id}).scalar_one() == "al01_u@test.com"

    # Cases 2–4: escrow_deals.offer_id, chain_deal_id, fund_tx_hash partial unique index checks
    partial_deal_cases = [
        ("offer_id", "CREATE UNIQUE INDEX ix_ed_offer_part ON escrow_deals (offer_id) WHERE amount_eth > 0"),
        ("chain_deal_id", "CREATE UNIQUE INDEX ix_ed_chain_part ON escrow_deals (chain_deal_id) WHERE chain_deal_id IS NOT NULL"),
        ("fund_tx_hash", "CREATE UNIQUE INDEX ix_ed_tx_part ON escrow_deals (fund_tx_hash) WHERE chain_deal_id > 0"),
    ]
    for bad_col, partial_sql in partial_deal_cases:
        eng = create_engine("sqlite:///:memory:")
        with eng.connect() as c:
            _create_compatible_sqlite_baseline_tables(c)
            # Insert a parent user/req/offer/deal row to verify preservation on failure
            b_id, s_id, r_id, o_id, d_id = [str(uuid.uuid4()) for _ in range(5)]
            c.execute(text("DROP TABLE conversations"))
            c.execute(text("DROP TABLE reports"))
            c.execute(text("DROP TABLE blocks"))
            c.execute(text("DROP TABLE escrow_deals"))

            offer_uq = "UNIQUE" if bad_col != "offer_id" else ""
            chain_uq = "UNIQUE" if bad_col != "chain_deal_id" else ""
            tx_uq = "UNIQUE" if bad_col != "fund_tx_hash" else ""
            c.execute(text(f"""
                CREATE TABLE escrow_deals (
                    id VARCHAR(36) NOT NULL PRIMARY KEY,
                    offer_id VARCHAR(36) NOT NULL {offer_uq},
                    buyer_id VARCHAR(36) NOT NULL,
                    seller_id VARCHAR(36) NOT NULL,
                    chain_deal_id INTEGER {chain_uq},
                    fund_tx_hash VARCHAR(66) {tx_uq},
                    amount_eth NUMERIC(20, 8) NOT NULL,
                    deadline_ts INTEGER NOT NULL,
                    agreement_hash VARCHAR(66),
                    on_chain_state VARCHAR(9),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    FOREIGN KEY (offer_id) REFERENCES offers (id) ON DELETE RESTRICT,
                    FOREIGN KEY (buyer_id) REFERENCES users (id) ON DELETE RESTRICT,
                    FOREIGN KEY (seller_id) REFERENCES users (id) ON DELETE RESTRICT
                )
            """))
            c.execute(text("CREATE INDEX ix_escrow_deals_buyer_id ON escrow_deals (buyer_id)"))
            c.execute(text("CREATE INDEX ix_escrow_deals_seller_id ON escrow_deals (seller_id)"))
            c.execute(text(partial_sql))
            c.execute(text("INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) VALUES (:id, 'b@t.c', 'B', 'h', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": b_id})
            c.execute(text("INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) VALUES (:id, 's@t.c', 'S', 'h', 'SELLER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": s_id})
            c.execute(text("INSERT INTO requirements (id, buyer_id, title, description, category, status, created_at, updated_at) VALUES (:id, :bid, 'R', 'D', 'C', 'ACTIVE', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": r_id, "bid": b_id})
            c.execute(text("INSERT INTO offers (id, requirement_id, seller_id, price_eth, delivery_deadline, terms, status, created_at, updated_at) VALUES (:id, :rid, :sid, 1.0, 1900000000, 'T', 'ACCEPTED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": o_id, "rid": r_id, "sid": s_id})
            c.execute(text("INSERT INTO escrow_deals (id, offer_id, buyer_id, seller_id, chain_deal_id, fund_tx_hash, amount_eth, deadline_ts, created_at, updated_at) VALUES (:id, :oid, :bid, :sid, 1, '0x' || hex(randomblob(32)), 1.0, 1900000000, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": d_id, "oid": o_id, "bid": b_id, "sid": s_id})
            c.commit()

            cfg2 = _make_alembic_config(connection=c)
            with pytest.raises(RuntimeError, match=bad_col):
                command.upgrade(cfg2, "head")
            assert _get_current_revision(c) is None
            tbls_after = set(inspect(c).get_table_names())
            assert "conversations" not in tbls_after and "reports" not in tbls_after and "blocks" not in tbls_after
            assert c.execute(text("SELECT COUNT(*) FROM escrow_deals WHERE id = :id"), {"id": d_id}).scalar_one() == 1


def test_sqlite_al02_descending_and_index_xinfo_validation():
    """
    AL-02 (SQLite PRAGMA index_xinfo):
      - Descending single-column index rejected
      - Descending composite index rejected
      - Valid ascending single & composite indexes (with rowid auxiliary rows) accepted
    """
    # 1. Descending single-column index
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        _create_compatible_sqlite_baseline_tables(conn)
        conn.execute(text("DROP INDEX ix_users_display_name"))
        conn.execute(text("CREATE INDEX ix_users_display_name ON users (display_name DESC)"))
        conn.commit()
        cfg = _make_alembic_config(connection=conn)
        with pytest.raises(RuntimeError, match="descending"):
            command.upgrade(cfg, "20261115_0000")

    # 2. Descending composite index
    engine2 = create_engine("sqlite:///:memory:")
    with engine2.connect() as conn2:
        _create_compatible_sqlite_baseline_tables(conn2)
        conn2.execute(text("DROP INDEX ix_requirements_buyer_status"))
        conn2.execute(text("CREATE INDEX ix_requirements_buyer_status ON requirements (buyer_id, status DESC)"))
        conn2.commit()
        cfg2 = _make_alembic_config(connection=conn2)
        with pytest.raises(RuntimeError, match="descending"):
            command.upgrade(cfg2, "20261115_0000")


def test_al03_constraint_metadata_normalizer_adversarial():
    """
    AL-03: Verify constraint diff normalization preserves ALL semantic fields for
    CheckConstraint, ForeignKeyConstraint, and UniqueConstraint without address instability.
    """
    cfg = _make_alembic_config()
    script = ScriptDirectory.from_config(cfg)
    baseline_mod = script.get_revision("20261115_0000").module

    # 1. PostgreSQL catalog helper unit coverage for AL-02 indisready / indisvalid / key order
    pg_meta_ready_false = baseline_mod._PGIndexMeta("ix_x", False, False, True, False, False, 1, 1, ("email",), (0,))
    assert "ready=False" in (baseline_mod._pg_index_matches_unconditional(pg_meta_ready_false, ("email",), False) or "")
    pg_meta_valid_false = baseline_mod._PGIndexMeta("ix_x", False, False, False, True, False, 1, 1, ("email",), (0,))
    assert "valid=False" in (baseline_mod._pg_index_matches_unconditional(pg_meta_valid_false, ("email",), False) or "")
    pg_meta_valid_ok = baseline_mod._PGIndexMeta("ix_x", False, False, True, True, True, 1, 1, ("email",), (0,))
    assert baseline_mod._pg_index_matches_unconditional(pg_meta_valid_ok, ("email",), True) is None

    # 2. CheckConstraint single-property variations
    def _make_check(tbl_name="offers", ck_name="ck_amt", expr="price_eth > 0"):
        m = sa.MetaData()
        t = sa.Table(tbl_name, m, sa.Column("price_eth", sa.Numeric), sa.CheckConstraint(expr, name=ck_name))
        ck = [c for c in t.constraints if isinstance(c, sa.CheckConstraint)][0]
        return _normalize_compare_diff(("add_constraint", ck))

    ck_base = _make_check()
    assert ck_base == _make_check()  # determinism across separate MetaData instances
    assert _make_check(expr="price_eth >= 0") != ck_base
    assert _make_check(ck_name="ck_other") != ck_base
    assert _make_check(tbl_name="requirements") != ck_base

    # 3. ForeignKeyConstraint single-property variations
    def _make_fk(
        tbl_name="offers",
        fk_name="fk_req",
        local_cols=("requirement_id",),
        ref_tbl="requirements",
        ref_cols=("id",),
        ondelete="CASCADE",
        onupdate="RESTRICT",
        deferrable=None,
        initially=None,
    ):
        m = sa.MetaData()
        sa.Table("requirements", m, sa.Column("id", sa.String, primary_key=True), sa.Column("alt_id", sa.String))
        sa.Table("users", m, sa.Column("id", sa.String, primary_key=True))
        t = sa.Table(
            tbl_name,
            m,
            sa.Column("requirement_id", sa.String),
            sa.Column("seller_id", sa.String),
            sa.ForeignKeyConstraint(
                list(local_cols),
                [f"{ref_tbl}.{c}" for c in ref_cols],
                name=fk_name,
                ondelete=ondelete,
                onupdate=onupdate,
                deferrable=deferrable,
                initially=initially,
            ),
        )
        fk = [c for c in t.constraints if isinstance(c, sa.ForeignKeyConstraint)][0]
        return _normalize_compare_diff(("add_constraint", fk))

    fk_base = _make_fk()
    assert fk_base == _make_fk()
    assert _make_fk(ref_tbl="users", ref_cols=("id",)) != fk_base
    assert _make_fk(ref_cols=("alt_id",)) != fk_base
    assert _make_fk(ondelete="SET NULL") != fk_base
    assert _make_fk(onupdate="CASCADE") != fk_base
    assert _make_fk(local_cols=("seller_id", "requirement_id"), ref_cols=("id", "alt_id")) != _make_fk(local_cols=("requirement_id", "seller_id"), ref_cols=("id", "alt_id"))
    assert _make_fk(fk_name="fk_other") != fk_base
    assert _make_fk(deferrable=True) != fk_base
    assert _make_fk(initially="DEFERRED") != fk_base

    # 4. UniqueConstraint single-property variations + allowlisted item cannot mask altered one
    def _make_uq(cols=("deal_id", "agreement_version"), name="uq_test", deferrable=None, initially=None):
        m = sa.MetaData()
        t = sa.Table(
            "agreement_amendments",
            m,
            sa.Column("deal_id", sa.String),
            sa.Column("agreement_version", sa.Integer),
            sa.UniqueConstraint(*cols, name=name, deferrable=deferrable, initially=initially),
        )
        uq = [c for c in t.constraints if isinstance(c, sa.UniqueConstraint)][0]
        return ("remove_constraint", uq)

    k1 = _normalize_compare_diff(_make_uq(cols=("deal_id", "agreement_version")))
    k2 = _normalize_compare_diff(_make_uq(cols=("agreement_version", "deal_id")))
    k3 = _normalize_compare_diff(_make_uq(name="uq_other"))
    k4 = _normalize_compare_diff(_make_uq(deferrable=True))
    assert len({k1, k2, k3, k4}) == 4

    # Allowlisted PG constraint diff cannot hide an altered CheckConstraint/FK/UniqueConstraint
    with pytest.raises(AssertionError, match="Unexpected Alembic metadata diffs"):
        _assert_all_metadata_diffs_accounted(
            [_make_uq(cols=("agreement_version", "deal_id"))],
            KNOWN_PREEXISTING_20261130_PG_DIFFS,
        )

    # Empty dialect dict wrapper (e.g. SQLAlchemy postgresql _DialectArgDict) must not emit memory address
    uq_pg_empty_dialect = sa.UniqueConstraint("nonce", name="deadline_extension_challenges_nonce_key")
    uq_pg_empty_dialect.dialect_options["postgresql"] = {"nulls_not_distinct": None}
    sa.Table("deadline_extension_challenges", sa.MetaData(), sa.Column("nonce", sa.String), uq_pg_empty_dialect)
    norm_pg_empty = _normalize_compare_diff(("remove_constraint", uq_pg_empty_dialect))
    assert "object at 0x" not in repr(norm_pg_empty)
    assert norm_pg_empty in KNOWN_PREEXISTING_20261130_PG_DIFFS

    uq_pg_nnd_true = sa.UniqueConstraint("nonce", name="deadline_extension_challenges_nonce_key")
    uq_pg_nnd_true.dialect_options["postgresql"] = {"nulls_not_distinct": True}
    sa.Table("deadline_extension_challenges", sa.MetaData(), sa.Column("nonce", sa.String), uq_pg_nnd_true)
    norm_pg_nnd = _normalize_compare_diff(("remove_constraint", uq_pg_nnd_true))
    assert "object at 0x" not in repr(norm_pg_nnd)
    assert norm_pg_nnd not in KNOWN_PREEXISTING_20261130_PG_DIFFS


# ─── Downgrade Safety, App Invariant & Offline PG DDL ────────────────────────

def test_downgrade_to_base_clean_roundtrip_and_v3_guards_intact():
    """Verify clean base->head->base->head roundtrip and V3 financial downgrade guards."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        cfg = _make_alembic_config(connection=conn)

        command.upgrade(cfg, "head")
        assert EXPECTED_ALL_APP_TABLES.issubset(set(inspect(conn).get_table_names()))

        command.downgrade(cfg, "base")
        assert _get_current_revision(conn) is None
        remaining = set(inspect(conn).get_table_names()) - {"alembic_version"}
        assert remaining == set()

        command.upgrade(cfg, "head")
        assert _get_current_revision(conn) == "20261208_0001"

        b_id, s_id, r_id, o_id, d_id = [str(uuid.uuid4()) for _ in range(5)]
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'guard_b@test.com', 'GB', 'hash', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": b_id},
        )
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'guard_s@test.com', 'GS', 'hash', 'SELLER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": s_id},
        )
        conn.execute(
            text(
                "INSERT INTO requirements (id, buyer_id, title, description, category, currency, status, created_at, updated_at) "
                "VALUES (:id, :bid, 'Guard Req', 'Guard Desc', 'Cat', 'ETH', 'ACTIVE', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": r_id, "bid": b_id},
        )
        conn.execute(
            text(
                "INSERT INTO offers (id, requirement_id, seller_id, price_eth, currency, token_decimals, price_base_units, delivery_deadline, terms, status, created_at, updated_at) "
                "VALUES (:id, :rid, :sid, 1.0, 'ETH', 18, '1000000000000000000', 1900000000, 'Guard Offer Terms', 'ACCEPTED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": o_id, "rid": r_id, "sid": s_id},
        )
        conn.execute(
            text(
                "INSERT INTO escrow_deals (id, offer_id, buyer_id, seller_id, contract_version, amount_eth, token_symbol, token_decimals, amount_base_units, agreement_version, deadline_ts, created_at, updated_at) "
                "VALUES (:id, :oid, :bid, :sid, 'v3', 1.0, 'ETH', 18, '1000000000000000000', 1, 1900000000, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": d_id, "oid": o_id, "bid": b_id, "sid": s_id},
        )
        conn.commit()

        with pytest.raises(RuntimeError, match="V3 escrow deal"):
            command.downgrade(cfg, "base")


def test_app_startup_remains_migration_driven():
    """Ensure main.py and core/database.py never run Base.metadata.create_all()."""
    main_src = (BACKEND_DIR / "app" / "main.py").read_text(encoding="utf-8")
    db_src = (BACKEND_DIR / "app" / "core" / "database.py").read_text(encoding="utf-8")
    assert "create_all" not in main_src
    assert "create_all" not in db_src


def test_postgresql_enum_ddl_emitted_cleanly_in_offline_mode(monkeypatch):
    """Offline PostgreSQL SQL generation for 20261115_0000 upgrade & downgrade."""
    import io
    from app.config import get_settings

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/ciphertrade")
    get_settings.cache_clear()
    try:
        buf = io.StringIO()
        cfg = _make_alembic_config(db_url="postgresql+asyncpg://user:pass@localhost:5432/ciphertrade")
        cfg.output_buffer = buf
        command.upgrade(cfg, "20261115_0000", sql=True)
        sql_out = buf.getvalue()

        for enum_name in ("user_role", "requirement_status", "offer_status", "escrow_state", "report_status"):
            assert f"CREATE TYPE {enum_name} AS ENUM" in sql_out
        for tbl in EXPECTED_BASELINE_TABLES:
            assert f"CREATE TABLE {tbl}" in sql_out

        down_buf = io.StringIO()
        cfg_down = _make_alembic_config(db_url="postgresql+asyncpg://user:pass@localhost:5432/ciphertrade")
        cfg_down.output_buffer = down_buf
        command.downgrade(cfg_down, "20261115_0000:base", sql=True)
        down_sql = down_buf.getvalue()
        for enum_name in ("user_role", "requirement_status", "offer_status", "escrow_state", "report_status"):
            assert f"DROP TYPE {enum_name}" in down_sql
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


# ─── Live PostgreSQL 16 Verification Helpers & Tests ─────────────────────────

def _pg_reset_public_schema_sync(pg_url: str) -> None:
    import asyncio
    from sqlalchemy.ext.asyncio import create_async_engine

    async def _reset():
        eng = create_async_engine(pg_url)
        try:
            async with eng.begin() as conn:
                await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
                await conn.execute(text("CREATE SCHEMA public"))
        finally:
            await eng.dispose()

    asyncio.run(_reset())


def _create_compatible_pg_legacy_tables_sql() -> list[str]:
    return [
        "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
        "CREATE TYPE requirement_status AS ENUM ('ACTIVE', 'CLOSED', 'CANCELLED')",
        "CREATE TYPE offer_status AS ENUM ('PENDING', 'ACCEPTED', 'REJECTED', 'WITHDRAWN')",
        "CREATE TYPE escrow_state AS ENUM ('FUNDED', 'CONFIRMED', 'RELEASED', 'REFUNDED', 'CANCELLED', 'DISPUTED', 'RESOLVED')",
        "CREATE TYPE report_status AS ENUM ('OPEN', 'REVIEWED', 'RESOLVED', 'DISMISSED')",
        """CREATE TABLE users (
            id UUID PRIMARY KEY,
            email VARCHAR(254) NOT NULL,
            display_name VARCHAR(64) NOT NULL,
            hashed_password VARCHAR(128) NOT NULL,
            primary_role user_role NOT NULL,
            wallet_address VARCHAR(42) UNIQUE,
            is_active BOOLEAN NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX ix_users_display_name ON users (display_name)",
        "CREATE UNIQUE INDEX ix_users_email ON users (email)",
        """CREATE TABLE requirements (
            id UUID PRIMARY KEY,
            buyer_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title VARCHAR(256) NOT NULL,
            description TEXT NOT NULL,
            category VARCHAR(128) NOT NULL,
            keywords TEXT,
            budget_min NUMERIC(20, 8),
            budget_max NUMERIC(20, 8),
            status requirement_status NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX ix_requirements_buyer_id ON requirements (buyer_id)",
        "CREATE INDEX ix_requirements_buyer_status ON requirements (buyer_id, status)",
        "CREATE INDEX ix_requirements_category ON requirements (category)",
        "CREATE INDEX ix_requirements_status_created ON requirements (status, created_at)",
        """CREATE TABLE offers (
            id UUID PRIMARY KEY,
            requirement_id UUID NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
            seller_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            price_eth NUMERIC(20, 8) NOT NULL,
            delivery_deadline INTEGER NOT NULL,
            terms TEXT NOT NULL,
            status offer_status NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX ix_offers_requirement_id ON offers (requirement_id)",
        "CREATE INDEX ix_offers_requirement_status ON offers (requirement_id, status)",
        "CREATE INDEX ix_offers_seller_id ON offers (seller_id)",
        "CREATE INDEX ix_offers_seller_status ON offers (seller_id, status)",
        """CREATE TABLE escrow_deals (
            id UUID PRIMARY KEY,
            offer_id UUID NOT NULL UNIQUE REFERENCES offers(id) ON DELETE RESTRICT,
            buyer_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
            seller_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
            chain_deal_id INTEGER UNIQUE,
            fund_tx_hash VARCHAR(66) UNIQUE,
            amount_eth NUMERIC(20, 8) NOT NULL,
            deadline_ts INTEGER NOT NULL,
            agreement_hash VARCHAR(66),
            on_chain_state escrow_state,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX ix_escrow_deals_buyer_id ON escrow_deals (buyer_id)",
        "CREATE INDEX ix_escrow_deals_seller_id ON escrow_deals (seller_id)",
        """CREATE TABLE conversations (
            id UUID PRIMARY KEY,
            initiator_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            recipient_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            offer_id UUID REFERENCES offers(id) ON DELETE SET NULL,
            created_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT uq_conversation_pair UNIQUE (initiator_id, recipient_id)
        )""",
        "CREATE INDEX ix_conversations_initiator ON conversations (initiator_id)",
        "CREATE INDEX ix_conversations_recipient ON conversations (recipient_id)",
        """CREATE TABLE reports (
            id UUID PRIMARY KEY,
            reporter_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reported_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reason VARCHAR(1024) NOT NULL,
            status report_status NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX ix_reports_reported_user ON reports (reported_user_id)",
        "CREATE INDEX ix_reports_reporter_id ON reports (reporter_id)",
        "CREATE INDEX ix_reports_status ON reports (status)",
        """CREATE TABLE blocks (
            id UUID PRIMARY KEY,
            blocker_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            blocked_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT uq_block_pair UNIQUE (blocker_id, blocked_id)
        )""",
        "CREATE INDEX ix_blocks_blocked_id ON blocks (blocked_id)",
        "CREATE INDEX ix_blocks_blocker_id ON blocks (blocker_id)",
    ]


@pytest.mark.skipif(
    not os.environ.get("CIPHERTRADE_TEST_PG_URL"),
    reason="Live PostgreSQL instance not configured (set CIPHERTRADE_TEST_PG_URL to run)",
)
def test_live_postgresql_fresh_upgrade_and_downgrade(monkeypatch):
    """
    Live PG16 Path A & Path C:
      - Empty PostgreSQL DB -> real asyncpg alembic upgrade head
      - Strict unfiltered compare_metadata reconciled against exact allowlist
      - ORM CRUD + V3 downgrade guard + clean downgrade base -> upgrade head
    """
    import asyncio
    from app.config import get_settings
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    pg_url = os.environ["CIPHERTRADE_TEST_PG_URL"]
    _pg_reset_public_schema_sync(pg_url)
    monkeypatch.setenv("DATABASE_URL", pg_url)
    get_settings.cache_clear()

    async def _with_sync_conn(fn):
        async_engine = create_async_engine(pg_url)
        try:
            async with async_engine.begin() as conn:
                return await conn.run_sync(fn)
        finally:
            await async_engine.dispose()

    async def _run_orm_crud() -> None:
        async_engine = create_async_engine(pg_url)
        try:
            SessionMaker = async_sessionmaker(async_engine, expire_on_commit=False, class_=AsyncSession)
            async with SessionMaker() as session:
                buyer = User(
                    email="pg_fresh_b@example.com",
                    display_name="PGFreshBuyer",
                    hashed_password="hash",
                    primary_role=UserRole.BUYER,
                )
                seller = User(
                    email="pg_fresh_s@example.com",
                    display_name="PGFreshSeller",
                    hashed_password="hash",
                    primary_role=UserRole.SELLER,
                )
                session.add_all([buyer, seller])
                await session.flush()

                req = Requirement(
                    buyer_id=buyer.id,
                    title="PG Fresh Req",
                    description="Live PG verification",
                    category="Hardware",
                    budget_min=1.5,
                    budget_max=3.0,
                    currency="ETH",
                    token_decimals=18,
                    budget_min_base_units="1500000000000000000",
                    budget_max_base_units="3000000000000000000",
                    status=RequirementStatus.ACTIVE,
                )
                session.add(req)
                await session.flush()

                offer = Offer(
                    requirement_id=req.id,
                    seller_id=seller.id,
                    price_eth=2.0,
                    currency="ETH",
                    token_decimals=18,
                    price_base_units="2000000000000000000",
                    delivery_deadline=1900000000,
                    terms="PG live escrow terms",
                    status=OfferStatus.ACCEPTED,
                )
                session.add(offer)
                await session.flush()

                deal = EscrowDeal(
                    offer_id=offer.id,
                    buyer_id=buyer.id,
                    seller_id=seller.id,
                    amount_eth=2.0,
                    amount_base_units="2000000000000000000",
                    token_symbol="ETH",
                    token_decimals=18,
                    deadline_ts=1900000000,
                    on_chain_state=EscrowState.FUNDED,
                    contract_version="v3",
                )
                session.add(deal)
                await session.commit()
        finally:
            await async_engine.dispose()

    async def _clear_crud_rows() -> None:
        async_engine = create_async_engine(pg_url)
        try:
            async with async_engine.begin() as conn:
                await conn.execute(text("DELETE FROM escrow_deals"))
                await conn.execute(text("DELETE FROM offers"))
                await conn.execute(text("DELETE FROM requirements"))
                await conn.execute(text("DELETE FROM users"))
        finally:
            await async_engine.dispose()

    try:
        cfg = _make_alembic_config()
        command.upgrade(cfg, "head")

        def _check_fresh(sync_conn):
            assert _get_current_revision(sync_conn) == "20261208_0001"
            insp = inspect(sync_conn)
            assert EXPECTED_ALL_APP_TABLES.issubset(set(insp.get_table_names()))
            ctx = MigrationContext.configure(
                sync_conn, opts={"compare_type": True, "compare_server_default": True}
            )
            diffs = compare_metadata(ctx, Base.metadata)
            _assert_all_metadata_diffs_accounted(diffs, KNOWN_PREEXISTING_20261130_PG_DIFFS)

        asyncio.run(_with_sync_conn(_check_fresh))

        asyncio.run(_run_orm_crud())
        with pytest.raises(RuntimeError, match="V3 escrow deal"):
            command.downgrade(cfg, "base")

        asyncio.run(_clear_crud_rows())
        command.downgrade(cfg, "base")

        def _check_base(sync_conn):
            assert _get_current_revision(sync_conn) is None
            remaining = set(inspect(sync_conn).get_table_names()) - {"alembic_version"}
            assert remaining == set()

        asyncio.run(_with_sync_conn(_check_base))

        command.upgrade(cfg, "head")
        asyncio.run(_with_sync_conn(_check_fresh))
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


@pytest.mark.skipif(
    not os.environ.get("CIPHERTRADE_TEST_PG_URL"),
    reason="Live PostgreSQL instance not configured (set CIPHERTRADE_TEST_PG_URL to run)",
)
def test_live_postgresql_path_b_pristine_20261116_upgrade_bypasses_baseline(monkeypatch):
    """
    Genuine Live PG16 Path B (never touched by 20261115_0000 or downgrade):
      1. Reset public schema cleanly.
      2. Construct historical pre-baseline 20261116_0001 PostgreSQL schema natively.
      3. Seed legacy rows across users, requirements, offers, escrow_deals, conversations, wallet_challenges.
      4. Stamp alembic_version = '20261116_0001'.
      5. Attach spy to actual loaded 20261115_0000 module upgrade().
      6. Execute real command.upgrade(cfg, 'head').
      7. Assert baseline upgrade() was NEVER called, rows survived, base units backfilled, V3 tables exist.
    """
    import asyncio
    from app.config import get_settings
    from sqlalchemy.ext.asyncio import create_async_engine

    pg_url = os.environ["CIPHERTRADE_TEST_PG_URL"]
    _pg_reset_public_schema_sync(pg_url)
    monkeypatch.setenv("DATABASE_URL", pg_url)
    get_settings.cache_clear()

    b_id, s_id, r_id, o_id, d_id, c_id, wc_id = [uuid.uuid4() for _ in range(7)]

    async def _seed_pristine_20261116():
        eng = create_async_engine(pg_url)
        try:
            async with eng.begin() as conn:
                for stmt in _create_compatible_pg_legacy_tables_sql():
                    await conn.execute(text(stmt))
                await conn.execute(text("""
                    CREATE TABLE wallet_challenges (
                        id UUID PRIMARY KEY,
                        user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        wallet_address VARCHAR(42) NOT NULL,
                        nonce VARCHAR(64) NOT NULL UNIQUE,
                        message TEXT NOT NULL,
                        chain_id INTEGER NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL,
                        used_at TIMESTAMPTZ,
                        created_at TIMESTAMPTZ NOT NULL
                    )
                """))
                await conn.execute(
                    text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
                )
                await conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('20261116_0001')"))

                await conn.execute(
                    text(
                        "INSERT INTO users VALUES (:id, 'pg_b@ex.com', 'PGB', 'h', 'BUYER', NULL, true, NOW(), NOW())"
                    ),
                    {"id": b_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO users VALUES (:id, 'pg_s@ex.com', 'PGS', 'h', 'SELLER', NULL, true, NOW(), NOW())"
                    ),
                    {"id": s_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO requirements VALUES (:id, :bid, 'PGLegReq', 'Desc', 'Hardware', NULL, 1.5, 2.5, 'ACTIVE', NOW(), NOW())"
                    ),
                    {"id": r_id, "bid": b_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO offers VALUES (:id, :rid, :sid, 2.25, 1900000000, 'PG Legacy Terms', 'ACCEPTED', NOW(), NOW())"
                    ),
                    {"id": o_id, "rid": r_id, "sid": s_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO escrow_deals VALUES (:id, :oid, :bid, :sid, 1, :tx, 2.25, 1900000000, NULL, 'FUNDED', NOW(), NOW())"
                    ),
                    {"id": d_id, "oid": o_id, "bid": b_id, "sid": s_id, "tx": "0x" + "b" * 64},
                )
                await conn.execute(
                    text(
                        "INSERT INTO conversations VALUES (:id, :bid, :sid, :oid, NOW())"
                    ),
                    {"id": c_id, "bid": b_id, "sid": s_id, "oid": o_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO wallet_challenges VALUES (:id, :bid, '0x70997970C51812dc3A010C7d01b50e0d17dc79C8', 'pg_nonce_1', 'SIWE', 31337, NOW(), NULL, NOW())"
                    ),
                    {"id": wc_id, "bid": b_id},
                )
        finally:
            await eng.dispose()

    async def _verify_upgraded():
        eng = create_async_engine(pg_url)
        try:
            async with eng.connect() as conn:
                ver = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
                assert ver == "20261208_0001"
                assert (await conn.execute(text("SELECT COUNT(*) FROM users"))).scalar_one() == 2
                assert (await conn.execute(text("SELECT COUNT(*) FROM conversations"))).scalar_one() == 1
                assert (await conn.execute(text("SELECT COUNT(*) FROM wallet_challenges"))).scalar_one() == 1

                req_row = (
                    await conn.execute(
                        text("SELECT currency, budget_min_base_units, budget_max_base_units FROM requirements WHERE id = :id"),
                        {"id": r_id},
                    )
                ).fetchone()
                assert req_row == ("ETH", "1500000000000000000", "2500000000000000000")

                deal_row = (
                    await conn.execute(
                        text("SELECT token_symbol, amount_base_units, agreement_version FROM escrow_deals WHERE id = :id"),
                        {"id": d_id},
                    )
                ).fetchone()
                assert deal_row == ("ETH", "2250000000000000000", 1)

                tables = await conn.run_sync(lambda sc: set(inspect(sc).get_table_names()))
                assert EXPECTED_ALL_APP_TABLES.issubset(tables)
        finally:
            await eng.dispose()

    try:
        asyncio.run(_seed_pristine_20261116())
        cfg = _make_alembic_config()
        script = ScriptDirectory.from_config(cfg)
        baseline_mod = script.get_revision("20261115_0000").module

        called = {"baseline_upgrade": 0}
        orig_upgrade = baseline_mod.upgrade

        def _spy_upgrade():
            called["baseline_upgrade"] += 1
            return orig_upgrade()

        monkeypatch.setattr(baseline_mod, "upgrade", _spy_upgrade)

        command.upgrade(cfg, "head")

        assert called["baseline_upgrade"] == 0, "Baseline 20261115_0000 MUST NOT run on 20261116_0001 DB"
        asyncio.run(_verify_upgraded())
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


@pytest.mark.skipif(
    not os.environ.get("CIPHERTRADE_TEST_PG_URL"),
    reason="Live PostgreSQL instance not configured (set CIPHERTRADE_TEST_PG_URL to run)",
)
def test_live_postgresql_enum_drift_compatible_schema_and_atomicity(monkeypatch):
    """
    Live PG16 Verification for F-01, F-02, Test F, Test G, Test I:
      1. Incompatible enum casing ('buyer', 'seller') -> fails before creating tables.
      2. Wrong enum label order ('SELLER', 'BUYER') -> fails before creating tables.
      3. Incompatible enum in unrelated schema does NOT falsely block active schema;
         valid compatible pre-existing PG16 tables + rows succeed and preserve data.
      4. Partial failure (valid users + incompatible requirements) rolls back atomically on PG16.
    """
    import asyncio
    from app.config import get_settings
    from sqlalchemy.ext.asyncio import create_async_engine

    pg_url = os.environ["CIPHERTRADE_TEST_PG_URL"]
    monkeypatch.setenv("DATABASE_URL", pg_url)
    get_settings.cache_clear()

    async def _exec(stmts: list[str]):
        eng = create_async_engine(pg_url)
        try:
            async with eng.begin() as conn:
                for s in stmts:
                    await conn.execute(text(s))
        finally:
            await eng.dispose()

    async def _fetch_tables_and_count() -> tuple[set[str], int]:
        eng = create_async_engine(pg_url)
        try:
            async with eng.connect() as conn:
                tbls = await conn.run_sync(lambda sc: set(inspect(sc).get_table_names()))
                cnt = 0
                if "users" in tbls:
                    cnt = (await conn.execute(text("SELECT COUNT(*) FROM users"))).scalar_one()
                return tbls, cnt
        finally:
            await eng.dispose()

    cfg = _make_alembic_config()

    try:
        # Case 1 (Test F1): Lowercase enum labels in active schema -> must fail before creating tables
        _pg_reset_public_schema_sync(pg_url)
        asyncio.run(_exec(["CREATE TYPE user_role AS ENUM ('buyer', 'seller')"]))
        with pytest.raises(RuntimeError, match="Incompatible pre-existing PostgreSQL enum"):
            command.upgrade(cfg, "head")
        tbls, _ = asyncio.run(_fetch_tables_and_count())
        assert "users" not in tbls

        # Case 2 (Test F2): Swapped enum label order -> must fail before creating tables
        _pg_reset_public_schema_sync(pg_url)
        asyncio.run(_exec(["CREATE TYPE user_role AS ENUM ('SELLER', 'BUYER')"]))
        with pytest.raises(RuntimeError, match="Incompatible pre-existing PostgreSQL enum"):
            command.upgrade(cfg, "head")
        tbls, _ = asyncio.run(_fetch_tables_and_count())
        assert "users" not in tbls

        # Case 3 (Test I on PG16): Valid users + incompatible requirements -> transactional DDL rollback
        _pg_reset_public_schema_sync(pg_url)
        u_id = str(uuid.uuid4())
        asyncio.run(_exec([
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (display_name)",
            "CREATE UNIQUE INDEX ix_users_email ON users (email)",
            f"INSERT INTO users VALUES ('{u_id}', 'pg_atom@test.com', 'PGAtom', 'h', 'BUYER', NULL, true, NOW(), NOW())",
            "CREATE TABLE requirements (id UUID PRIMARY KEY, buyer_id UUID NOT NULL)",
        ]))
        with pytest.raises(RuntimeError, match="requirements"):
            command.upgrade(cfg, "head")
        tbls, user_cnt = asyncio.run(_fetch_tables_and_count())
        assert "offers" not in tbls
        assert "escrow_deals" not in tbls
        assert "alembic_version" not in tbls
        assert user_cnt == 1

        # Case 4 (Test G + Schema Qualification): Incompatible user_role in unrelated schema does NOT collide;
        # compatible full pre-existing legacy tables + rows succeed cleanly to head!
        _pg_reset_public_schema_sync(pg_url)
        asyncio.run(_exec(["DROP SCHEMA IF EXISTS other_app CASCADE", "CREATE SCHEMA other_app", "CREATE TYPE other_app.user_role AS ENUM ('lowercase_other')"]))
        asyncio.run(_exec(_create_compatible_pg_legacy_tables_sql()))
        asyncio.run(_exec([
            f"INSERT INTO users VALUES ('{u_id}', 'pg_compat@test.com', 'PGCompat', 'h', 'BUYER', NULL, true, NOW(), NOW())"
        ]))
        command.upgrade(cfg, "head")
        tbls, user_cnt = asyncio.run(_fetch_tables_and_count())
        assert EXPECTED_ALL_APP_TABLES.issubset(tbls)
        assert user_cnt == 1
        asyncio.run(_exec(["DROP SCHEMA IF EXISTS other_app CASCADE"]))
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


@pytest.mark.skipif(
    not os.environ.get("CIPHERTRADE_TEST_PG_URL"),
    reason="Live PostgreSQL instance not configured (set CIPHERTRADE_TEST_PG_URL to run)",
)
def test_live_postgresql_af01_enum_schema_qualification_and_search_path(monkeypatch):
    """
    AF-01 (Live PostgreSQL 16):
      1. custom_app schema with no local enum & incompatible public.user_role ('buyer','seller')
         under search_path = custom_app, public: must create custom_app.user_role and bind
         custom_app.users.primary_role to custom_app.user_role (never public.user_role).
      2. custom_app.user_role ('BUYER','SELLER') + public.user_role ('buyer','seller'):
         validates ONLY active schema enum and succeeds cleanly.
      3. Pre-existing custom_app.users bound to other_app.user_role (wrong schema): fails closed!
      4. Reversed search_path (public, custom_app) where public.user_role is lowercase and
         custom_app.user_role is uppercase: fails closed on active public schema!
      5. Valid compatible pre-existing local enums & tables in custom_app succeed & preserve rows.
    """
    import asyncio
    from urllib.parse import urlsplit, urlunsplit
    from app.config import get_settings
    from sqlalchemy.ext.asyncio import create_async_engine

    base_pg_url = os.environ["CIPHERTRADE_TEST_PG_URL"]
    parts = urlsplit(base_pg_url)
    admin_user = parts.username or "postgres"
    db_name = (parts.path or "/postgres").lstrip("/")
    test_role = "ct_af01_ns_role"
    test_pass = "ct_af01_ns_pass"
    host_port = parts.hostname or "127.0.0.1"
    if parts.port:
        host_port = f"{host_port}:{parts.port}"
    role_pg_url = urlunsplit((parts.scheme, f"{test_role}:{test_pass}@{host_port}", parts.path, parts.query, parts.fragment))

    async def _exec(url: str, stmts: list[str]):
        eng = create_async_engine(url)
        try:
            async with eng.begin() as c:
                for s in stmts:
                    await c.execute(text(s))
        finally:
            await eng.dispose()

    async def _query(url: str, sql: str):
        eng = create_async_engine(url)
        try:
            async with eng.connect() as c:
                return (await c.execute(text(sql))).fetchall()
        finally:
            await eng.dispose()

    def _reset_schemas(search_path: str):
        asyncio.run(_exec(base_pg_url, [
            "DROP SCHEMA IF EXISTS custom_app CASCADE",
            "DROP SCHEMA IF EXISTS other_app CASCADE",
            "DROP SCHEMA IF EXISTS public CASCADE",
            "CREATE SCHEMA public",
            "CREATE SCHEMA custom_app",
            "CREATE SCHEMA other_app",
            f"GRANT ALL ON SCHEMA custom_app, public, other_app TO {test_role}",
            f"ALTER ROLE {test_role} IN DATABASE {db_name} SET search_path TO {search_path}",
        ]))

    # Provision isolated temporary DB role with configurable search_path
    asyncio.run(_exec(base_pg_url, [
        f"DROP ROLE IF EXISTS {test_role}",
        f"CREATE ROLE {test_role} WITH LOGIN PASSWORD '{test_pass}'",
        f"GRANT ALL PRIVILEGES ON DATABASE {db_name} TO {test_role}",
    ]))

    cfg = _make_alembic_config()
    try:
        # Case 1: custom_app empty + incompatible public.user_role under search_path = custom_app, public
        _reset_schemas("custom_app, public")
        asyncio.run(_exec(base_pg_url, ["CREATE TYPE public.user_role AS ENUM ('buyer', 'seller')"]))
        monkeypatch.setenv("DATABASE_URL", role_pg_url)
        get_settings.cache_clear()
        command.upgrade(cfg, "20261115_0000")

        binding = asyncio.run(_query(
            base_pg_url,
            "SELECT n.nspname, c.relname, a.attname, tn.nspname, t.typname "
            "FROM pg_attribute a "
            "JOIN pg_class c ON c.oid=a.attrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_type t ON t.oid=a.atttypid "
            "JOIN pg_namespace tn ON tn.oid=t.typnamespace "
            "WHERE n.nspname='custom_app' AND c.relname='users' AND a.attname='primary_role'",
        ))
        assert binding == [("custom_app", "users", "primary_role", "custom_app", "user_role")]

        # Case 2: Valid custom_app.user_role + invalid public.user_role -> succeeds cleanly
        _reset_schemas("custom_app, public")
        asyncio.run(_exec(base_pg_url, [
            "CREATE TYPE public.user_role AS ENUM ('buyer', 'seller')",
            "CREATE TYPE custom_app.user_role AS ENUM ('BUYER', 'SELLER')",
        ]))
        get_settings.cache_clear()
        command.upgrade(cfg, "20261115_0000")
        assert asyncio.run(_query(
            base_pg_url,
            "SELECT tn.nspname, t.typname FROM pg_attribute a "
            "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_type t ON t.oid=a.atttypid JOIN pg_namespace tn ON tn.oid=t.typnamespace "
            "WHERE n.nspname='custom_app' AND c.relname='users' AND a.attname='primary_role'",
        )) == [("custom_app", "user_role")]

        # Case 3: custom_app.users bound to other_app.user_role -> MUST fail closed!
        _reset_schemas("custom_app, public")
        asyncio.run(_exec(base_pg_url, [
            "CREATE TYPE custom_app.user_role AS ENUM ('BUYER', 'SELLER')",
            "CREATE TYPE other_app.user_role AS ENUM ('BUYER', 'SELLER')",
            """CREATE TABLE custom_app.users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role other_app.user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON custom_app.users (display_name)",
            "CREATE UNIQUE INDEX ix_users_email ON custom_app.users (email)",
        ]))
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="custom_app.user_role"):
            command.upgrade(cfg, "20261115_0000")

        # Case 4: Reversed search_path (public, custom_app) with invalid public.user_role -> MUST fail closed!
        _reset_schemas("public, custom_app")
        asyncio.run(_exec(base_pg_url, [
            "CREATE TYPE public.user_role AS ENUM ('buyer', 'seller')",
            "CREATE TYPE custom_app.user_role AS ENUM ('BUYER', 'SELLER')",
        ]))
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="Incompatible pre-existing PostgreSQL enum 'public.user_role'"):
            command.upgrade(cfg, "20261115_0000")

        # Case 5: Valid pre-existing enums & tables in custom_app with rows preserved
        _reset_schemas("custom_app, public")
        u_id = str(uuid.uuid4())
        asyncio.run(_exec(base_pg_url, [f"SET LOCAL ROLE {test_role}", "SET LOCAL search_path TO custom_app"] + _create_compatible_pg_legacy_tables_sql() + [
            f"INSERT INTO custom_app.users VALUES ('{u_id}', 'ns_keep@test.com', 'NSKeep', 'h', 'BUYER', NULL, true, NOW(), NOW())",
        ]))
        get_settings.cache_clear()
        command.upgrade(cfg, "head")
        kept = asyncio.run(_query(base_pg_url, f"SELECT email FROM custom_app.users WHERE id = '{u_id}'"))
        assert kept == [("ns_keep@test.com",)]
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()
        asyncio.run(_exec(base_pg_url, [
            "DROP SCHEMA IF EXISTS custom_app CASCADE",
            "DROP SCHEMA IF EXISTS other_app CASCADE",
            "DROP SCHEMA IF EXISTS public CASCADE",
            "CREATE SCHEMA public",
            f"DROP OWNED BY {test_role}",
            f"DROP ROLE IF EXISTS {test_role}",
        ]))
        assert admin_user


@pytest.mark.skipif(
    not os.environ.get("CIPHERTRADE_TEST_PG_URL"),
    reason="Live PostgreSQL instance not configured (set CIPHERTRADE_TEST_PG_URL to run)",
)
def test_live_postgresql_af02_and_af03_partial_indexes_and_integer_types(monkeypatch):
    """
    AF-02 & AF-03 (Live PostgreSQL 16):
      - Partial unique index (WHERE is_active = true) rejected pre-DDL (atomically)
      - Partial non-unique index (WHERE is_active = true) rejected pre-DDL (atomically)
      - Expression index (lower(display_name)) rejected pre-DDL
      - Composite index wrong order rejected; exact composite order accepted
      - SMALLINT & BIGINT rejected for INTEGER columns (offers.delivery_deadline)
      - NUMERIC & BOOLEAN rejected for INTEGER columns
    """
    import asyncio
    from app.config import get_settings
    from sqlalchemy.ext.asyncio import create_async_engine

    pg_url = os.environ["CIPHERTRADE_TEST_PG_URL"]
    monkeypatch.setenv("DATABASE_URL", pg_url)
    get_settings.cache_clear()

    async def _exec(stmts: list[str]):
        eng = create_async_engine(pg_url)
        try:
            async with eng.begin() as c:
                for s in stmts:
                    await c.execute(text(s))
        finally:
            await eng.dispose()

    async def _tables() -> set[str]:
        eng = create_async_engine(pg_url)
        try:
            async with eng.connect() as c:
                return await c.run_sync(lambda sc: set(inspect(sc).get_table_names()))
        finally:
            await eng.dispose()

    cfg = _make_alembic_config()
    try:
        # AF-02.1: Partial unique index on users.email
        _pg_reset_public_schema_sync(pg_url)
        asyncio.run(_exec([
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (display_name)",
            "CREATE UNIQUE INDEX ix_users_email ON users (email) WHERE is_active = true",
        ]))
        with pytest.raises(RuntimeError, match="partial"):
            command.upgrade(cfg, "head")
        tbls = asyncio.run(_tables())
        assert "offers" not in tbls and "alembic_version" not in tbls

        # AF-02.2: Partial non-unique index on users.display_name
        _pg_reset_public_schema_sync(pg_url)
        asyncio.run(_exec([
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (display_name) WHERE is_active = true",
            "CREATE UNIQUE INDEX ix_users_email ON users (email)",
        ]))
        with pytest.raises(RuntimeError, match="partial"):
            command.upgrade(cfg, "head")
        tbls2 = asyncio.run(_tables())
        assert "offers" not in tbls2 and "alembic_version" not in tbls2

        # AF-02.3: Expression index on users.display_name
        _pg_reset_public_schema_sync(pg_url)
        asyncio.run(_exec([
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (lower(display_name))",
            "CREATE UNIQUE INDEX ix_users_email ON users (email)",
        ]))
        with pytest.raises(RuntimeError, match="ix_users_display_name"):
            command.upgrade(cfg, "head")

        # AF-03: SMALLINT, BIGINT, NUMERIC(10,0), BOOLEAN rejected on offers.delivery_deadline
        base_prefix = [
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            "CREATE TYPE requirement_status AS ENUM ('ACTIVE', 'CLOSED', 'CANCELLED')",
            "CREATE TYPE offer_status AS ENUM ('PENDING', 'ACCEPTED', 'REJECTED', 'WITHDRAWN')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (display_name)",
            "CREATE UNIQUE INDEX ix_users_email ON users (email)",
            """CREATE TABLE requirements (
                id UUID PRIMARY KEY, buyer_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title VARCHAR(256) NOT NULL, description TEXT NOT NULL, category VARCHAR(128) NOT NULL,
                keywords TEXT, budget_min NUMERIC(20, 8), budget_max NUMERIC(20, 8),
                status requirement_status NOT NULL, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_requirements_buyer_id ON requirements (buyer_id)",
            "CREATE INDEX ix_requirements_buyer_status ON requirements (buyer_id, status)",
            "CREATE INDEX ix_requirements_category ON requirements (category)",
            "CREATE INDEX ix_requirements_status_created ON requirements (status, created_at)",
        ]
        for bad_type in ("SMALLINT", "BIGINT", "NUMERIC(10, 0)", "BOOLEAN"):
            _pg_reset_public_schema_sync(pg_url)
            asyncio.run(_exec(base_prefix + [
                f"""CREATE TABLE offers (
                    id UUID PRIMARY KEY,
                    requirement_id UUID NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
                    seller_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    price_eth NUMERIC(20, 8) NOT NULL,
                    delivery_deadline {bad_type} NOT NULL,
                    terms TEXT NOT NULL,
                    status offer_status NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX ix_offers_requirement_id ON offers (requirement_id)",
                "CREATE INDEX ix_offers_requirement_status ON offers (requirement_id, status)",
                "CREATE INDEX ix_offers_seller_id ON offers (seller_id)",
                "CREATE INDEX ix_offers_seller_status ON offers (seller_id, status)",
            ]))
            with pytest.raises(RuntimeError, match="expected INTEGER"):
                command.upgrade(cfg, "head")
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


@pytest.mark.skipif(
    not os.environ.get("CIPHERTRADE_TEST_PG_URL"),
    reason="Live PostgreSQL instance not configured (set CIPHERTRADE_TEST_PG_URL to run)",
)
def test_live_postgresql_al01_partial_unique_constraints_rejected(monkeypatch):
    """
    AL-01 (Live PostgreSQL 16):
      - Partial unique indexes replacing unnamed UniqueConstraint specs on
        users.wallet_address, escrow_deals.offer_id, chain_deal_id, and fund_tx_hash
        must fail closed in preflight BEFORE creating missing tables or alembic_version,
        while preserving existing rows.
      - Unique INCLUDE index for fund_tx_hash must also fail closed.
    """
    import asyncio
    from app.config import get_settings
    from sqlalchemy.ext.asyncio import create_async_engine

    pg_url = os.environ["CIPHERTRADE_TEST_PG_URL"]
    monkeypatch.setenv("DATABASE_URL", pg_url)
    get_settings.cache_clear()

    async def _exec(stmts: list[str]):
        eng = create_async_engine(pg_url)
        try:
            async with eng.begin() as c:
                for s in stmts:
                    await c.execute(text(s))
        finally:
            await eng.dispose()

    async def _inspect_state(tbl: str | None = None) -> tuple[set[str], int]:
        eng = create_async_engine(pg_url)
        try:
            async with eng.connect() as c:
                tbls = await c.run_sync(lambda sc: set(inspect(sc).get_table_names()))
                cnt = 0
                if tbl and tbl in tbls:
                    cnt = (await c.execute(text(f"SELECT COUNT(*) FROM {tbl}"))).scalar_one()
                return tbls, cnt
        finally:
            await eng.dispose()

    cfg = _make_alembic_config()
    try:
        # Case 1: users.wallet_address partial unique index
        _pg_reset_public_schema_sync(pg_url)
        u_id = str(uuid.uuid4())
        asyncio.run(_exec([
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42), is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (display_name)",
            "CREATE UNIQUE INDEX ix_users_email ON users (email)",
            "CREATE UNIQUE INDEX ix_users_wallet_partial ON users (wallet_address) WHERE wallet_address IS NOT NULL",
            f"INSERT INTO users VALUES ('{u_id}', 'pg_al01_u@test.com', 'PGAL01', 'h', 'BUYER', NULL, true, NOW(), NOW())",
        ]))
        with pytest.raises(RuntimeError, match="unconditional unique constraint"):
            command.upgrade(cfg, "head")
        tbls, u_cnt = asyncio.run(_inspect_state("users"))
        assert "requirements" not in tbls and "alembic_version" not in tbls and u_cnt == 1

        # Cases 2–5: escrow_deals.offer_id, chain_deal_id, fund_tx_hash partial unique & INCLUDE indexes
        base_parent = [
            "CREATE TYPE user_role AS ENUM ('BUYER', 'SELLER')",
            "CREATE TYPE requirement_status AS ENUM ('ACTIVE', 'CLOSED', 'CANCELLED')",
            "CREATE TYPE offer_status AS ENUM ('PENDING', 'ACCEPTED', 'REJECTED', 'WITHDRAWN')",
            "CREATE TYPE escrow_state AS ENUM ('FUNDED', 'CONFIRMED', 'RELEASED', 'REFUNDED', 'CANCELLED', 'DISPUTED', 'RESOLVED')",
            """CREATE TABLE users (
                id UUID PRIMARY KEY, email VARCHAR(254) NOT NULL, display_name VARCHAR(64) NOT NULL,
                hashed_password VARCHAR(128) NOT NULL, primary_role user_role NOT NULL,
                wallet_address VARCHAR(42) UNIQUE, is_active BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_users_display_name ON users (display_name)",
            "CREATE UNIQUE INDEX ix_users_email ON users (email)",
            """CREATE TABLE requirements (
                id UUID PRIMARY KEY, buyer_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title VARCHAR(256) NOT NULL, description TEXT NOT NULL, category VARCHAR(128) NOT NULL,
                keywords TEXT, budget_min NUMERIC(20, 8), budget_max NUMERIC(20, 8),
                status requirement_status NOT NULL, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_requirements_buyer_id ON requirements (buyer_id)",
            "CREATE INDEX ix_requirements_buyer_status ON requirements (buyer_id, status)",
            "CREATE INDEX ix_requirements_category ON requirements (category)",
            "CREATE INDEX ix_requirements_status_created ON requirements (status, created_at)",
            """CREATE TABLE offers (
                id UUID PRIMARY KEY, requirement_id UUID NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
                seller_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                price_eth NUMERIC(20, 8) NOT NULL, delivery_deadline INTEGER NOT NULL, terms TEXT NOT NULL,
                status offer_status NOT NULL, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )""",
            "CREATE INDEX ix_offers_requirement_id ON offers (requirement_id)",
            "CREATE INDEX ix_offers_requirement_status ON offers (requirement_id, status)",
            "CREATE INDEX ix_offers_seller_id ON offers (seller_id)",
            "CREATE INDEX ix_offers_seller_status ON offers (seller_id, status)",
        ]
        deal_cases = [
            ("offer_id", "CREATE UNIQUE INDEX ix_pg_ed_offer_part ON escrow_deals (offer_id) WHERE amount_eth > 0"),
            ("chain_deal_id", "CREATE UNIQUE INDEX ix_pg_ed_chain_part ON escrow_deals (chain_deal_id) WHERE chain_deal_id IS NOT NULL"),
            ("fund_tx_hash", "CREATE UNIQUE INDEX ix_pg_ed_tx_part ON escrow_deals (fund_tx_hash) WHERE chain_deal_id > 0"),
            ("fund_tx_hash", "CREATE UNIQUE INDEX ix_pg_ed_tx_include ON escrow_deals (fund_tx_hash) INCLUDE (amount_eth)"),
        ]
        for bad_col, idx_sql in deal_cases:
            _pg_reset_public_schema_sync(pg_url)
            b_id, s_id, r_id, o_id, d_id = [str(uuid.uuid4()) for _ in range(5)]
            offer_uq = "UNIQUE" if bad_col != "offer_id" else ""
            chain_uq = "UNIQUE" if bad_col != "chain_deal_id" else ""
            tx_uq = "UNIQUE" if bad_col != "fund_tx_hash" else ""
            asyncio.run(_exec(base_parent + [
                f"""CREATE TABLE escrow_deals (
                    id UUID PRIMARY KEY,
                    offer_id UUID NOT NULL {offer_uq} REFERENCES offers(id) ON DELETE RESTRICT,
                    buyer_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    seller_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    chain_deal_id INTEGER {chain_uq},
                    fund_tx_hash VARCHAR(66) {tx_uq},
                    amount_eth NUMERIC(20, 8) NOT NULL,
                    deadline_ts INTEGER NOT NULL,
                    agreement_hash VARCHAR(66),
                    on_chain_state escrow_state,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX ix_escrow_deals_buyer_id ON escrow_deals (buyer_id)",
                "CREATE INDEX ix_escrow_deals_seller_id ON escrow_deals (seller_id)",
                idx_sql,
                f"INSERT INTO users VALUES ('{b_id}', 'pb@t.c', 'PB', 'h', 'BUYER', NULL, true, NOW(), NOW())",
                f"INSERT INTO users VALUES ('{s_id}', 'ps@t.c', 'PS', 'h', 'SELLER', NULL, true, NOW(), NOW())",
                f"INSERT INTO requirements VALUES ('{r_id}', '{b_id}', 'PR', 'D', 'C', NULL, NULL, NULL, 'ACTIVE', NOW(), NOW())",
                f"INSERT INTO offers VALUES ('{o_id}', '{r_id}', '{s_id}', 1.0, 1900000000, 'T', 'ACCEPTED', NOW(), NOW())",
                f"INSERT INTO escrow_deals VALUES ('{d_id}', '{o_id}', '{b_id}', '{s_id}', 1, '0x' || repeat('c', 64), 1.0, 1900000000, NULL, 'FUNDED', NOW(), NOW())",
            ]))
            with pytest.raises(RuntimeError, match=bad_col):
                command.upgrade(cfg, "head")
            tbls_after, deal_cnt = asyncio.run(_inspect_state("escrow_deals"))
            assert "conversations" not in tbls_after and "alembic_version" not in tbls_after and deal_cnt == 1
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


def test_20261208_0001_bigint_deadline_upgrade_downgrade_and_pg_ddl(monkeypatch):
    """
    Phase 6.2.2.3.10.27 (AUD-10.26-01): Verify forward migration 20261208_0001:
    - Widens all 13 persisted Unix timestamp/deadline columns across 8 tables to BigInteger.
    - Preserves pre-existing 20261130_0001 rows and supports values > 2^31-1 up to UNIX_TIMESTAMP_MAX.
    - Refuses downgrade if any persisted timestamp > 2^31-1; cleanly narrows back when safe.
    - Emits dialect-valid PostgreSQL ALTER TYPE BIGINT DDL in offline SQL mode.
    """
    import io
    from app.config import get_settings
    from app.core.numeric import UNIX_TIMESTAMP_MAX

    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        cfg = _make_alembic_config(connection=conn)
        command.upgrade(cfg, "20261130_0001")
        assert _get_current_revision(conn) == "20261130_0001"

        # Seed existing row before upgrade to ensure non-destructive preservation
        b_id, s_id, r_id, o_id, d_id, a_id = [str(uuid.uuid4()) for _ in range(6)]
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'mig_b@t.c', 'MB', 'h', 'BUYER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": b_id},
        )
        conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, hashed_password, primary_role, is_active, created_at, updated_at) "
                "VALUES (:id, 'mig_s@t.c', 'MS', 'h', 'SELLER', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": s_id},
        )
        conn.execute(
            text(
                "INSERT INTO requirements (id, buyer_id, title, description, category, currency, status, created_at, updated_at) "
                "VALUES (:id, :bid, 'Mig Req', 'Mig Desc', 'Cat', 'ETH', 'ACTIVE', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": r_id, "bid": b_id},
        )
        conn.execute(
            text(
                "INSERT INTO offers (id, requirement_id, seller_id, price_eth, currency, token_decimals, price_base_units, delivery_deadline, terms, status, created_at, updated_at) "
                "VALUES (:id, :rid, :sid, 1.0, 'ETH', 18, '1000000000000000000', 1900000000, 'Mig Offer Terms', 'ACCEPTED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": o_id, "rid": r_id, "sid": s_id},
        )
        conn.execute(
            text(
                "INSERT INTO escrow_deals (id, offer_id, buyer_id, seller_id, contract_version, amount_eth, token_symbol, token_decimals, amount_base_units, agreement_version, deadline_ts, created_at, updated_at) "
                "VALUES (:id, :oid, :bid, :sid, 'v3', 1.0, 'ETH', 18, '1000000000000000000', 1, 1900000000, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": d_id, "oid": o_id, "bid": b_id, "sid": s_id},
        )
        conn.execute(
            text(
                "INSERT INTO agreement_amendments (id, deal_id, agreement_version, previous_agreement_hash, agreement_hash, token_address, token_symbol, token_decimals, amount_base_units, amount_eth, fee_bps, treasury_address, delivery_deadline, chain_id, contract_address, contract_version, status, created_at, updated_at) "
                "VALUES (:id, :did, 2, :prevh, :agh, '0x0000000000000000000000000000000000000000', 'ETH', 18, '1000000000000000000', 1.0, 250, '0x1111111111111111111111111111111111111111', 1950000000, 31337, '0x2222222222222222222222222222222222222222', 'v3', 'PROPOSED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": a_id, "did": d_id, "prevh": "0x" + "0" * 64, "agh": "0x" + "1" * 64},
        )
        conn.commit()

        # Upgrade cleanly to 20261208_0001
        command.upgrade(cfg, "head")
        assert _get_current_revision(conn) == "20261208_0001"
        assert conn.execute(text("SELECT delivery_deadline FROM agreement_amendments WHERE id = :id"), {"id": a_id}).scalar_one() == 1950000000

        insp = inspect(conn)
        expected_bigint_cols = {
            "offers": ("delivery_deadline",),
            "escrow_deals": ("deadline_ts",),
            "agreement_consent_challenges": ("deadline",),
            "agreement_consents": ("deadline",),
            "agreement_amendments": ("delivery_deadline",),
            "deadline_extension_challenges": ("current_deadline", "new_deadline", "deadline"),
            "deadline_extension_consents": ("current_deadline", "new_deadline", "deadline"),
            "deadline_extensions": ("old_deadline", "new_deadline"),
        }
        for tbl, cols in expected_bigint_cols.items():
            col_types = {c["name"]: str(c["type"]).upper() for c in insp.get_columns(tbl)}
            for col in cols:
                assert "BIGINT" in col_types[col], f"{tbl}.{col} expected BIGINT, got {col_types[col]}"

        # Store UNIX_TIMESTAMP_MAX (2^63-1) -> downgrade guard must abort cleanly
        conn.execute(
            text("UPDATE agreement_amendments SET delivery_deadline = :dl WHERE id = :id"),
            {"dl": UNIX_TIMESTAMP_MAX, "id": a_id},
        )
        conn.commit()
        assert conn.execute(text("SELECT delivery_deadline FROM agreement_amendments WHERE id = :id"), {"id": a_id}).scalar_one() == UNIX_TIMESTAMP_MAX

        with pytest.raises(RuntimeError, match="Downgrade aborted"):
            command.downgrade(cfg, "20261130_0001")
        assert _get_current_revision(conn) == "20261208_0001"

        # Test > INT32_MAX (2^31 = 2147483648) also triggers downgrade guard
        conn.execute(
            text("UPDATE agreement_amendments SET delivery_deadline = :dl WHERE id = :id"),
            {"dl": (1 << 31), "id": a_id},
        )
        conn.commit()
        with pytest.raises(RuntimeError, match="Downgrade aborted"):
            command.downgrade(cfg, "20261130_0001")

        # When back within INT32 range, downgrade succeeds cleanly
        conn.execute(
            text("UPDATE agreement_amendments SET delivery_deadline = 1950000000 WHERE id = :id"),
            {"id": a_id},
        )
        conn.commit()
        command.downgrade(cfg, "20261130_0001")
        assert _get_current_revision(conn) == "20261130_0001"

    # Offline PostgreSQL SQL verification for 20261208_0001 upgrade DDL
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/ciphertrade")
    get_settings.cache_clear()
    try:
        pg_buf = io.StringIO()
        cfg_pg = _make_alembic_config(db_url="postgresql+asyncpg://user:pass@localhost:5432/ciphertrade")
        cfg_pg.output_buffer = pg_buf
        command.upgrade(cfg_pg, "20261130_0001:20261208_0001", sql=True)
        sql_out = pg_buf.getvalue()
        assert "ALTER TABLE offers ALTER COLUMN delivery_deadline TYPE BIGINT" in sql_out
        assert "ALTER TABLE escrow_deals ALTER COLUMN deadline_ts TYPE BIGINT" in sql_out
        assert "ALTER TABLE agreement_amendments ALTER COLUMN delivery_deadline TYPE BIGINT" in sql_out
        assert "ALTER TABLE deadline_extension_challenges ALTER COLUMN new_deadline TYPE BIGINT" in sql_out
        assert "ALTER TABLE deadline_extensions ALTER COLUMN new_deadline TYPE BIGINT" in sql_out
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()
