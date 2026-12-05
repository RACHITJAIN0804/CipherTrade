"""Create baseline marketplace schema

Revision ID: 20261115_0000
Revises: None
Create Date: 2026-11-15 12:00:00.000000

Creates the foundational pre-V3 legacy tables required before
20261116_0001_create_wallet_challenges and subsequent migrations:
  - users
  - requirements
  - offers
  - escrow_deals
  - conversations
  - reports
  - blocks

Backward-compatibility & safety invariants:
  - Existing databases already stamped at 20261116_0001 (or later) do not
    re-execute this revision on ``alembic upgrade head``.
  - If any baseline table or PostgreSQL enum type already exists in an
    unstamped database, a strict preflight check validates the entire expected
    historical baseline schema (columns, types, precision/length, nullability,
    defaults, primary keys, foreign keys + ON DELETE rules, unique constraints,
    ordered indexes, and PostgreSQL enum labels/order/casing) BEFORE creating
    any missing objects. Partial or incompatible schemas fail closed.
"""
from __future__ import annotations

from collections import namedtuple
from typing import Any, Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '20261115_0000'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_ENUM_DEFINITIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('user_role', ('BUYER', 'SELLER')),
    ('requirement_status', ('ACTIVE', 'CLOSED', 'CANCELLED')),
    ('offer_status', ('PENDING', 'ACCEPTED', 'REJECTED', 'WITHDRAWN')),
    (
        'escrow_state',
        ('FUNDED', 'CONFIRMED', 'RELEASED', 'REFUNDED', 'CANCELLED', 'DISPUTED', 'RESOLVED'),
    ),
    ('report_status', ('OPEN', 'REVIEWED', 'RESOLVED', 'DISMISSED')),
)
_ENUM_MAP: dict[str, tuple[str, ...]] = dict(_ENUM_DEFINITIONS)


# Note: Avoid @dataclass with ``from __future__ import annotations`` inside Alembic
# revision scripts, because Alembic loads revisions outside ``sys.modules``.
_ColSpec = namedtuple(
    '_ColSpec',
    ('name', 'kind', 'nullable', 'length', 'precision', 'scale', 'enum_name', 'allow_true_default'),
    defaults=(None, None, None, None, False),
)
_FKSpec = namedtuple('_FKSpec', ('columns', 'referred_table', 'referred_columns', 'ondelete'))
_UniqueSpec = namedtuple('_UniqueSpec', ('name', 'columns'))
_IndexSpec = namedtuple('_IndexSpec', ('name', 'columns', 'unique'))
_TableSpec = namedtuple(
    '_TableSpec',
    ('name', 'columns', 'pk_columns', 'foreign_keys', 'unique_constraints', 'indexes'),
)


# Explicit, self-contained historical pre-20261123 / pre-V3 baseline schema specification.
_BASELINE_SCHEMA_SPEC: tuple[_TableSpec, ...] = (
    _TableSpec(
        name='users',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('email', 'string', False, length=254),
            _ColSpec('display_name', 'string', False, length=64),
            _ColSpec('hashed_password', 'string', False, length=128),
            _ColSpec('primary_role', 'enum', False, enum_name='user_role'),
            _ColSpec('wallet_address', 'string', True, length=42),
            _ColSpec('is_active', 'boolean', False, allow_true_default=True),
            _ColSpec('created_at', 'datetime_tz', False),
            _ColSpec('updated_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(),
        unique_constraints=(_UniqueSpec(None, ('wallet_address',)),),
        indexes=(
            _IndexSpec('ix_users_display_name', ('display_name',), False),
            _IndexSpec('ix_users_email', ('email',), True),
        ),
    ),
    _TableSpec(
        name='requirements',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('buyer_id', 'uuid', False),
            _ColSpec('title', 'string', False, length=256),
            _ColSpec('description', 'text', False),
            _ColSpec('category', 'string', False, length=128),
            _ColSpec('keywords', 'text', True),
            _ColSpec('budget_min', 'numeric', True, precision=20, scale=8),
            _ColSpec('budget_max', 'numeric', True, precision=20, scale=8),
            _ColSpec('status', 'enum', False, enum_name='requirement_status'),
            _ColSpec('created_at', 'datetime_tz', False),
            _ColSpec('updated_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(_FKSpec(('buyer_id',), 'users', ('id',), 'CASCADE'),),
        unique_constraints=(),
        indexes=(
            _IndexSpec('ix_requirements_buyer_id', ('buyer_id',), False),
            _IndexSpec('ix_requirements_buyer_status', ('buyer_id', 'status'), False),
            _IndexSpec('ix_requirements_category', ('category',), False),
            _IndexSpec('ix_requirements_status_created', ('status', 'created_at'), False),
        ),
    ),
    _TableSpec(
        name='offers',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('requirement_id', 'uuid', False),
            _ColSpec('seller_id', 'uuid', False),
            _ColSpec('price_eth', 'numeric', False, precision=20, scale=8),
            _ColSpec('delivery_deadline', 'integer', False),
            _ColSpec('terms', 'text', False),
            _ColSpec('status', 'enum', False, enum_name='offer_status'),
            _ColSpec('created_at', 'datetime_tz', False),
            _ColSpec('updated_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(
            _FKSpec(('requirement_id',), 'requirements', ('id',), 'CASCADE'),
            _FKSpec(('seller_id',), 'users', ('id',), 'CASCADE'),
        ),
        unique_constraints=(),
        indexes=(
            _IndexSpec('ix_offers_requirement_id', ('requirement_id',), False),
            _IndexSpec('ix_offers_requirement_status', ('requirement_id', 'status'), False),
            _IndexSpec('ix_offers_seller_id', ('seller_id',), False),
            _IndexSpec('ix_offers_seller_status', ('seller_id', 'status'), False),
        ),
    ),
    _TableSpec(
        name='escrow_deals',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('offer_id', 'uuid', False),
            _ColSpec('buyer_id', 'uuid', False),
            _ColSpec('seller_id', 'uuid', False),
            _ColSpec('chain_deal_id', 'integer', True),
            _ColSpec('fund_tx_hash', 'string', True, length=66),
            _ColSpec('amount_eth', 'numeric', False, precision=20, scale=8),
            _ColSpec('deadline_ts', 'integer', False),
            _ColSpec('agreement_hash', 'string', True, length=66),
            _ColSpec('on_chain_state', 'enum', True, enum_name='escrow_state'),
            _ColSpec('created_at', 'datetime_tz', False),
            _ColSpec('updated_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(
            _FKSpec(('offer_id',), 'offers', ('id',), 'RESTRICT'),
            _FKSpec(('buyer_id',), 'users', ('id',), 'RESTRICT'),
            _FKSpec(('seller_id',), 'users', ('id',), 'RESTRICT'),
        ),
        unique_constraints=(
            _UniqueSpec(None, ('offer_id',)),
            _UniqueSpec(None, ('chain_deal_id',)),
            _UniqueSpec(None, ('fund_tx_hash',)),
        ),
        indexes=(
            _IndexSpec('ix_escrow_deals_buyer_id', ('buyer_id',), False),
            _IndexSpec('ix_escrow_deals_seller_id', ('seller_id',), False),
        ),
    ),
    _TableSpec(
        name='conversations',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('initiator_id', 'uuid', False),
            _ColSpec('recipient_id', 'uuid', False),
            _ColSpec('offer_id', 'uuid', True),
            _ColSpec('created_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(
            _FKSpec(('initiator_id',), 'users', ('id',), 'CASCADE'),
            _FKSpec(('recipient_id',), 'users', ('id',), 'CASCADE'),
            _FKSpec(('offer_id',), 'offers', ('id',), 'SET NULL'),
        ),
        unique_constraints=(_UniqueSpec('uq_conversation_pair', ('initiator_id', 'recipient_id')),),
        indexes=(
            _IndexSpec('ix_conversations_initiator', ('initiator_id',), False),
            _IndexSpec('ix_conversations_recipient', ('recipient_id',), False),
        ),
    ),
    _TableSpec(
        name='reports',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('reporter_id', 'uuid', False),
            _ColSpec('reported_user_id', 'uuid', False),
            _ColSpec('reason', 'string', False, length=1024),
            _ColSpec('status', 'enum', False, enum_name='report_status'),
            _ColSpec('created_at', 'datetime_tz', False),
            _ColSpec('updated_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(
            _FKSpec(('reporter_id',), 'users', ('id',), 'CASCADE'),
            _FKSpec(('reported_user_id',), 'users', ('id',), 'CASCADE'),
        ),
        unique_constraints=(),
        indexes=(
            _IndexSpec('ix_reports_reported_user', ('reported_user_id',), False),
            _IndexSpec('ix_reports_reporter_id', ('reporter_id',), False),
            _IndexSpec('ix_reports_status', ('status',), False),
        ),
    ),
    _TableSpec(
        name='blocks',
        columns=(
            _ColSpec('id', 'uuid', False),
            _ColSpec('blocker_id', 'uuid', False),
            _ColSpec('blocked_id', 'uuid', False),
            _ColSpec('created_at', 'datetime_tz', False),
        ),
        pk_columns=('id',),
        foreign_keys=(
            _FKSpec(('blocker_id',), 'users', ('id',), 'CASCADE'),
            _FKSpec(('blocked_id',), 'users', ('id',), 'CASCADE'),
        ),
        unique_constraints=(_UniqueSpec('uq_block_pair', ('blocker_id', 'blocked_id')),),
        indexes=(
            _IndexSpec('ix_blocks_blocked_id', ('blocked_id',), False),
            _IndexSpec('ix_blocks_blocker_id', ('blocker_id',), False),
        ),
    ),
)


def _validate_existing_pg_enums(conn, target_schema: str | None = None) -> None:
    """
    Validate any pre-existing PostgreSQL enum types in the active schema against
    exact expected names, type kind ('e'), label values, order, and casing.
    """
    if conn.dialect.name != 'postgresql':
        return

    schema_name = target_schema or conn.execute(sa.text("SELECT current_schema()")).scalar_one()

    for enum_name, expected_labels in _ENUM_DEFINITIONS:
        type_row = conn.execute(
            sa.text(
                "SELECT t.oid, t.typtype "
                "FROM pg_catalog.pg_type t "
                "JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = :schema AND t.typname = :typname"
            ),
            {"schema": schema_name, "typname": enum_name},
        ).fetchone()
        if type_row is None:
            continue

        type_oid, raw_typtype = type_row
        typtype = raw_typtype.decode('ascii') if isinstance(raw_typtype, (bytes, bytearray)) else str(raw_typtype)
        if typtype != 'e':
            raise RuntimeError(
                f"Incompatible pre-existing PostgreSQL type '{schema_name}.{enum_name}': "
                f"expected ENUM (typtype='e'), found typtype={typtype!r}."
            )

        label_rows = conn.execute(
            sa.text(
                "SELECT e.enumlabel "
                "FROM pg_catalog.pg_enum e "
                "WHERE e.enumtypid = :type_oid "
                "ORDER BY e.enumsortorder ASC"
            ),
            {"type_oid": type_oid},
        ).fetchall()
        actual_labels = tuple(r[0] for r in label_rows)
        if actual_labels != expected_labels:
            raise RuntimeError(
                f"Incompatible pre-existing PostgreSQL enum '{schema_name}.{enum_name}': "
                f"expected labels {expected_labels}, found {actual_labels}."
            )


def _validate_pg_column_enum_binding(
    conn,
    table_name: str,
    col_name: str,
    expected_enum_name: str,
    expected_schema: str,
) -> None:
    """
    Verify directly from PostgreSQL catalogs that an enum-backed column resolves
    to the exact enum type in ``expected_schema`` rather than shadowing across
    ``search_path`` or referencing another schema.
    """
    row = conn.execute(
        sa.text(
            "SELECT tn.nspname, t.typname, t.typtype "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace cn ON cn.oid = c.relnamespace "
            "JOIN pg_catalog.pg_type t ON t.oid = a.atttypid "
            "JOIN pg_catalog.pg_namespace tn ON tn.oid = t.typnamespace "
            "WHERE cn.nspname = :table_schema "
            "  AND c.relname = :table_name "
            "  AND a.attname = :col_name "
            "  AND a.attnum > 0 "
            "  AND NOT a.attisdropped"
        ),
        {
            "table_schema": expected_schema,
            "table_name": table_name,
            "col_name": col_name,
        },
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"Baseline table '{expected_schema}.{table_name}' column '{col_name}': "
            "unable to resolve PostgreSQL column type metadata."
        )
    typ_schema, typ_name, raw_typtype = row
    typtype = raw_typtype.decode('ascii') if isinstance(raw_typtype, (bytes, bytearray)) else str(raw_typtype)
    if typtype != 'e' or typ_name != expected_enum_name or typ_schema != expected_schema:
        raise RuntimeError(
            f"Baseline table '{expected_schema}.{table_name}' column '{col_name}': "
            f"expected enum '{expected_schema}.{expected_enum_name}' (typtype='e'), "
            f"found '{typ_schema}.{typ_name}' (typtype={typtype!r})."
        )


def _validate_column_type(
    conn,
    table_name: str,
    spec: _ColSpec,
    actual_type: Any,
    dialect_name: str,
    target_schema: str | None = None,
) -> None:
    """Validate a reflected column SQLAlchemy type against its baseline ColSpec."""
    is_pg = dialect_name == 'postgresql'

    if spec.kind == 'uuid':
        if is_pg:
            if not isinstance(actual_type, (sa.Uuid, postgresql.UUID)):
                raise RuntimeError(
                    f"Baseline table '{table_name}' column '{spec.name}': "
                    f"expected UUID, found {actual_type!r}."
                )
        else:
            is_sa_uuid = isinstance(actual_type, sa.Uuid)
            is_uuid_char = isinstance(actual_type, (sa.CHAR, sa.String)) and getattr(actual_type, 'length', None) in (32, 36)
            if not (is_sa_uuid or is_uuid_char):
                raise RuntimeError(
                    f"Baseline table '{table_name}' column '{spec.name}': "
                    f"expected UUID/CHAR(32)/VARCHAR(36), found {actual_type!r}."
                )
        return

    if spec.kind == 'string':
        if (
            isinstance(actual_type, (sa.Text, sa.Enum, postgresql.ENUM))
            or not isinstance(actual_type, sa.String)
            or getattr(actual_type, 'length', None) != spec.length
        ):
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected VARCHAR({spec.length}), found {actual_type!r}."
            )
        return

    if spec.kind == 'text':
        # Note: Text subclasses String in SQLAlchemy, check Text explicitly and disallow bounded VARCHAR
        if not isinstance(actual_type, sa.Text):
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected TEXT, found {actual_type!r}."
            )
        return

    if spec.kind == 'integer':
        type_name_upper = type(actual_type).__name__.upper()
        is_exact_integer = (
            isinstance(actual_type, sa.Integer)
            and not isinstance(actual_type, (sa.SmallInteger, sa.BigInteger, sa.Boolean))
            and type_name_upper in ('INTEGER', 'INT')
        )
        if not is_exact_integer:
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected INTEGER, found {actual_type!r}."
            )
        return

    if spec.kind == 'boolean':
        if not isinstance(actual_type, sa.Boolean):
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected BOOLEAN, found {actual_type!r}."
            )
        return

    if spec.kind == 'numeric':
        if (
            not isinstance(actual_type, sa.Numeric)
            or getattr(actual_type, 'precision', None) != spec.precision
            or getattr(actual_type, 'scale', None) != spec.scale
        ):
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected NUMERIC({spec.precision}, {spec.scale}), found {actual_type!r}."
            )
        return

    if spec.kind == 'datetime_tz':
        if not isinstance(actual_type, sa.DateTime):
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected DATETIME/TIMESTAMPTZ, found {actual_type!r}."
            )
        if is_pg and not bool(getattr(actual_type, 'timezone', False)):
            raise RuntimeError(
                f"Baseline table '{table_name}' column '{spec.name}': "
                f"expected TIMESTAMP WITH TIME ZONE, found timezone=False ({actual_type!r})."
            )
        return

    if spec.kind == 'enum':
        assert spec.enum_name is not None
        expected_labels = _ENUM_MAP[spec.enum_name]
        if is_pg:
            expected_schema = target_schema or conn.execute(sa.text("SELECT current_schema()")).scalar_one()
            actual_schema = getattr(actual_type, 'schema', None)
            reflected_enums = tuple(getattr(actual_type, 'enums', ()) or ())
            if (
                not isinstance(actual_type, (sa.Enum, postgresql.ENUM))
                or getattr(actual_type, 'name', None) != spec.enum_name
                or (actual_schema is not None and actual_schema != expected_schema)
                or (reflected_enums and reflected_enums != expected_labels)
            ):
                raise RuntimeError(
                    f"Baseline table '{table_name}' column '{spec.name}': "
                    f"expected PostgreSQL enum '{expected_schema}.{spec.enum_name}', found {actual_type!r}."
                )
            _validate_pg_column_enum_binding(
                conn,
                table_name=table_name,
                col_name=spec.name,
                expected_enum_name=spec.enum_name,
                expected_schema=expected_schema,
            )
        else:
            min_len = max(len(lbl) for lbl in expected_labels)
            is_varchar_enum = isinstance(actual_type, sa.String) and not isinstance(actual_type, sa.Text)
            col_len = getattr(actual_type, 'length', None)
            if not is_varchar_enum or (col_len is not None and col_len < min_len):
                raise RuntimeError(
                    f"Baseline table '{table_name}' column '{spec.name}': "
                    f"expected VARCHAR(>={min_len}) enum storage, found {actual_type!r}."
                )
        return

    raise AssertionError(f"Unhandled baseline column kind: {spec.kind}")


def _validate_column_default(table_name: str, spec: _ColSpec, actual_default: Any) -> None:
    """Validate that pre-existing columns do not have unexpected incompatible server defaults."""
    if actual_default is None:
        return
    normalized = str(actual_default).strip().lower()
    if spec.allow_true_default and normalized in ('true', '1', '(true)', '(1)'):
        return
    raise RuntimeError(
        f"Baseline table '{table_name}' column '{spec.name}': "
        f"unexpected server default {actual_default!r}."
    )


_SQLiteIndexMeta = namedtuple(
    '_SQLiteIndexMeta',
    (
        'name',
        'unique',
        'origin',
        'partial',
        'key_cols',
        'has_invalid_key',
        'has_desc',
        'has_non_binary_coll',
        'has_unexpected_aux',
    ),
)

_PGIndexMeta = namedtuple(
    '_PGIndexMeta',
    (
        'name',
        'has_pred',
        'has_exprs',
        'indisvalid',
        'indisready',
        'indisunique',
        'indnatts',
        'indnkeyatts',
        'key_cols',
        'indoptions',
    ),
)


def _sqlite_indexes_catalog(conn, table_name: str) -> dict[str, _SQLiteIndexMeta]:
    """
    Inspect SQLite native ``PRAGMA index_list`` and ``PRAGMA index_xinfo`` for ``table_name``.

    Key rows (``key == 1``) are separated cleanly from expected rowid auxiliary rows
    (``key == 0, cid == -1, col_name is None``) so descending keys, expression keys,
    non-BINARY collations, and partial indexes are rejected without breaking valid tables.
    """
    catalog: dict[str, _SQLiteIndexMeta] = {}
    list_rows = conn.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall()
    for row in list_rows:
        # row: (seq, name, unique, origin, partial)
        idx_name = str(row[1])
        is_unique = bool(row[2])
        origin = str(row[3])
        is_partial = bool(row[4]) if len(row) >= 5 else False

        xinfo_rows = conn.execute(sa.text(f'PRAGMA index_xinfo("{idx_name}")')).fetchall()
        # xinfo row: (seqno, cid, name, desc, coll, key)
        sorted_rows = sorted(xinfo_rows, key=lambda r: r[0])
        key_rows = [r for r in sorted_rows if bool(r[5])]
        aux_rows = [r for r in sorted_rows if not bool(r[5])]

        key_cols = tuple(r[2] for r in key_rows)
        has_invalid_key = (not key_rows) or any(int(r[1]) < 0 or r[2] is None for r in key_rows)
        has_desc = any(bool(r[3]) for r in key_rows)
        has_non_binary_coll = any(str(r[4] or '').upper() != 'BINARY' for r in key_rows)
        has_unexpected_aux = any(int(r[1]) != -1 or r[2] is not None for r in aux_rows)

        catalog[idx_name] = _SQLiteIndexMeta(
            name=idx_name,
            unique=is_unique,
            origin=origin,
            partial=is_partial,
            key_cols=key_cols,
            has_invalid_key=has_invalid_key,
            has_desc=has_desc,
            has_non_binary_coll=has_non_binary_coll,
            has_unexpected_aux=has_unexpected_aux,
        )
    return catalog


def _sqlite_unconditional_unique_col_sets(
    sqlite_catalog: dict[str, _SQLiteIndexMeta],
    actual_indexes_by_name: dict[str, dict[str, Any]],
) -> set[tuple[str, ...]]:
    """
    Detect unconditional SQLite ``UNIQUE`` constraints / unique indexes from native
    catalog metadata (rejecting partial, expression, descending, or custom-collated entries).
    """
    unique_cols: set[tuple[str, ...]] = set()
    for meta in sqlite_catalog.values():
        if not (meta.unique and meta.origin in ('u', 'c')):
            continue
        if (
            meta.partial
            or meta.has_invalid_key
            or meta.has_desc
            or meta.has_non_binary_coll
            or meta.has_unexpected_aux
            or not meta.key_cols
        ):
            continue
        reflected_idx = actual_indexes_by_name.get(meta.name)
        if reflected_idx is not None and not _index_metadata_is_unconditional(reflected_idx):
            continue
        unique_cols.add(meta.key_cols)
    return unique_cols


def _validate_pg_indexes_catalog(conn, table_name: str, schema: str) -> dict[str, _PGIndexMeta]:
    """
    Query ``pg_index`` + ``pg_attribute`` metadata for ``schema.table_name`` to
    enforce unconditional, non-expression, valid, ready btree index coverage with
    exact ordered key columns and without INCLUDE columns.
    """
    rows = conn.execute(
        sa.text(
            "SELECT ic.relname, "
            "       (i.indpred IS NOT NULL) AS has_pred, "
            "       (i.indexprs IS NOT NULL) AS has_exprs, "
            "       i.indisvalid, "
            "       i.indisready, "
            "       i.indisunique, "
            "       i.indnatts, "
            "       i.indnkeyatts, "
            "       ARRAY("
            "           SELECT a.attname "
            "           FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) "
            "           LEFT JOIN pg_catalog.pg_attribute a "
            "             ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
            "           WHERE k.ord <= i.indnkeyatts "
            "           ORDER BY k.ord ASC"
            "       ) AS key_cols, "
            "       i.indoption::int2[] AS indoptions "
            "FROM pg_catalog.pg_index i "
            "JOIN pg_catalog.pg_class c ON c.oid = i.indrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid "
            "WHERE n.nspname = :schema AND c.relname = :table_name"
        ),
        {"schema": schema, "table_name": table_name},
    ).fetchall()
    return {
        str(r[0]): _PGIndexMeta(
            name=str(r[0]),
            has_pred=bool(r[1]),
            has_exprs=bool(r[2]),
            indisvalid=bool(r[3]),
            indisready=bool(r[4]),
            indisunique=bool(r[5]),
            indnatts=int(r[6]),
            indnkeyatts=int(r[7]),
            key_cols=tuple(r[8] or ()),
            indoptions=tuple(int(x) for x in (r[9] or ())),
        )
        for r in rows
    }


def _index_dialect_failure_reason(actual_idx: dict[str, Any]) -> str | None:
    """Return a failure reason if reflected SQLAlchemy index metadata indicates partial/expression/non-btree/sorted."""
    if actual_idx.get('expressions'):
        return f"expression indexes are incompatible with baseline schema ({actual_idx.get('expressions')!r})"
    if actual_idx.get('column_sorting'):
        return f"non-default index column sorting is incompatible with baseline schema ({actual_idx.get('column_sorting')!r})"
    if actual_idx.get('include_columns'):
        return f"INCLUDE index columns are incompatible with baseline schema ({actual_idx.get('include_columns')!r})"

    dialect_opts = actual_idx.get('dialect_options') or {}
    if not isinstance(dialect_opts, dict):
        return f"unexpected dialect_options metadata ({dialect_opts!r})"

    for opt_key, opt_val in dialect_opts.items():
        key_l = str(opt_key).lower()
        if 'where' in key_l or 'predicate' in key_l:
            if opt_val is not None:
                return f"partial/predicate index rejected ({opt_key}={opt_val!r})"
        elif key_l.endswith('_using'):
            if opt_val is not None and str(opt_val).lower() != 'btree':
                return f"expected btree index access method, found {opt_key}={opt_val!r}"
        elif key_l.endswith('_include'):
            if opt_val:
                return f"unexpected index INCLUDE option ({opt_key}={opt_val!r})"
        elif key_l == 'duplicates_constraint':
            continue
        elif opt_val not in (None, False, [], (), {}):
            return f"unexpected dialect option changing index semantics ({opt_key}={opt_val!r})"
    return None


def _index_metadata_is_unconditional(actual_idx: dict[str, Any]) -> bool:
    """Return True only if reflected index metadata represents an unconditional ascending btree index."""
    return _index_dialect_failure_reason(actual_idx) is None


def _pg_index_matches_unconditional(
    pg_meta: _PGIndexMeta | None,
    expected_cols: tuple[str, ...],
    expected_unique: bool,
) -> str | None:
    """Return None when ``pg_meta`` satisfies exact unconditional PostgreSQL requirements, else an error reason."""
    if pg_meta is None:
        return "unable to verify unconditional PostgreSQL pg_index metadata"
    if (
        pg_meta.has_pred
        or pg_meta.has_exprs
        or not pg_meta.indisvalid
        or not pg_meta.indisready
        or pg_meta.indnatts != pg_meta.indnkeyatts
    ):
        return (
            f"incompatible PostgreSQL pg_index flags (partial={pg_meta.has_pred}, "
            f"expressions={pg_meta.has_exprs}, valid={pg_meta.indisvalid}, ready={pg_meta.indisready}, "
            f"total_atts={pg_meta.indnatts}, key_atts={pg_meta.indnkeyatts})"
        )
    if pg_meta.key_cols != expected_cols or any(c is None for c in pg_meta.key_cols):
        return f"expected key column order {expected_cols}, found {pg_meta.key_cols}"
    if pg_meta.indisunique != expected_unique:
        return f"expected unique={expected_unique}, found unique={pg_meta.indisunique}"
    if any(opt != 0 for opt in pg_meta.indoptions):
        return f"expected default ascending key options, found indoption={pg_meta.indoptions!r}"
    return None


def _validate_index_unconditional(
    table_name: str,
    idx_spec: _IndexSpec,
    actual_idx: dict[str, Any],
    dialect_name: str,
    sqlite_catalog: dict[str, _SQLiteIndexMeta],
    pg_catalog_meta: dict[str, _PGIndexMeta],
) -> None:
    """Reject partial, expression, descending, non-BINARY, INCLUDE, non-btree, invalid, or not-ready indexes."""
    actual_cols = tuple(actual_idx.get('column_names') or ())
    if actual_cols != idx_spec.columns or any(c is None for c in actual_cols):
        raise RuntimeError(
            f"Baseline table '{table_name}' index '{idx_spec.name}': "
            f"expected column order {idx_spec.columns}, found {actual_cols}."
        )
    if bool(actual_idx.get('unique')) != idx_spec.unique:
        raise RuntimeError(
            f"Baseline table '{table_name}' index '{idx_spec.name}': "
            f"expected unique={idx_spec.unique}, found unique={bool(actual_idx.get('unique'))}."
        )
    dialect_reason = _index_dialect_failure_reason(actual_idx)
    if dialect_reason is not None:
        raise RuntimeError(
            f"Baseline table '{table_name}' index '{idx_spec.name}': {dialect_reason}."
        )

    if dialect_name == 'sqlite':
        meta = sqlite_catalog.get(idx_spec.name)
        if meta is None or meta.partial:
            raise RuntimeError(
                f"Baseline table '{table_name}' index '{idx_spec.name}': "
                "SQLite index is missing or marked partial in PRAGMA index_list."
            )
        if meta.has_invalid_key or meta.key_cols != idx_spec.columns:
            raise RuntimeError(
                f"Baseline table '{table_name}' index '{idx_spec.name}': "
                f"SQLite index key columns {meta.key_cols} do not match expected {idx_spec.columns}."
            )
        if meta.has_desc:
            raise RuntimeError(
                f"Baseline table '{table_name}' index '{idx_spec.name}': "
                "descending SQLite index key columns are incompatible with baseline schema."
            )
        if meta.has_non_binary_coll or meta.has_unexpected_aux:
            raise RuntimeError(
                f"Baseline table '{table_name}' index '{idx_spec.name}': "
                "non-BINARY collation or unexpected auxiliary SQLite index entry is incompatible with baseline schema."
            )
        if meta.unique != idx_spec.unique:
            raise RuntimeError(
                f"Baseline table '{table_name}' index '{idx_spec.name}': "
                f"expected unique={idx_spec.unique}, found unique={meta.unique}."
            )

    if dialect_name == 'postgresql':
        pg_reason = _pg_index_matches_unconditional(
            pg_catalog_meta.get(idx_spec.name),
            idx_spec.columns,
            idx_spec.unique,
        )
        if pg_reason is not None:
            raise RuntimeError(
                f"Baseline table '{table_name}' index '{idx_spec.name}': {pg_reason}."
            )


def _validate_existing_table(conn, insp, spec: _TableSpec, dialect_name: str, schema: str | None) -> None:
    """
    Validate columns, types, nullability, defaults, PK, FKs, unconditional unique constraints,
    and unconditional ordered baseline indexes.

    Extra non-conflicting indexes outside ``_BASELINE_SCHEMA_SPEC`` are permitted on existing
    databases as a backward-compatible allowance.
    """
    actual_cols_list = insp.get_columns(spec.name, schema=schema)
    actual_cols = {c['name']: c for c in actual_cols_list}
    expected_col_names = [c.name for c in spec.columns]
    actual_col_names = [c['name'] for c in actual_cols_list]

    missing_cols = [c for c in expected_col_names if c not in actual_cols]
    unexpected_cols = [c for c in actual_col_names if c not in set(expected_col_names)]
    if missing_cols or unexpected_cols:
        raise RuntimeError(
            f"Incompatible pre-existing baseline table '{spec.name}': "
            f"missing columns={missing_cols}, unexpected columns={unexpected_cols}."
        )

    for col_spec in spec.columns:
        col_info = actual_cols[col_spec.name]
        _validate_column_type(conn, spec.name, col_spec, col_info['type'], dialect_name, target_schema=schema)
        if bool(col_info['nullable']) != col_spec.nullable:
            raise RuntimeError(
                f"Baseline table '{spec.name}' column '{col_spec.name}': "
                f"expected nullable={col_spec.nullable}, found nullable={col_info['nullable']}."
            )
        _validate_column_default(spec.name, col_spec, col_info.get('default'))

    # Primary key
    pk_cols = tuple(insp.get_pk_constraint(spec.name, schema=schema).get('constrained_columns') or ())
    if pk_cols != spec.pk_columns:
        raise RuntimeError(
            f"Baseline table '{spec.name}': expected primary key {spec.pk_columns}, found {pk_cols}."
        )

    # Foreign keys & ON DELETE rules
    actual_fks = insp.get_foreign_keys(spec.name, schema=schema)
    if len(actual_fks) != len(spec.foreign_keys):
        raise RuntimeError(
            f"Baseline table '{spec.name}': expected {len(spec.foreign_keys)} foreign key(s), "
            f"found {len(actual_fks)}."
        )
    for fk_spec in spec.foreign_keys:
        matched = False
        for afk in actual_fks:
            ondelete = ((afk.get('options') or {}).get('ondelete') or '').upper()
            if (
                tuple(afk.get('constrained_columns') or ()) == fk_spec.columns
                and afk.get('referred_table') == fk_spec.referred_table
                and tuple(afk.get('referred_columns') or ()) == fk_spec.referred_columns
                and ondelete == fk_spec.ondelete
            ):
                matched = True
                break
        if not matched:
            raise RuntimeError(
                f"Baseline table '{spec.name}': missing expected foreign key "
                f"{fk_spec.columns} -> {fk_spec.referred_table}{fk_spec.referred_columns} "
                f"ON DELETE {fk_spec.ondelete}."
            )

    # Collect native index catalogs once per table for both unique constraints and ordered indexes
    actual_uniques = insp.get_unique_constraints(spec.name, schema=schema)
    actual_indexes = insp.get_indexes(spec.name, schema=schema)
    idx_by_name = {idx['name']: idx for idx in actual_indexes if idx.get('name')}

    sqlite_catalog = _sqlite_indexes_catalog(conn, spec.name) if dialect_name == 'sqlite' else {}
    sqlite_uniques = (
        _sqlite_unconditional_unique_col_sets(sqlite_catalog, idx_by_name)
        if dialect_name == 'sqlite'
        else set()
    )
    pg_catalog_meta = (
        _validate_pg_indexes_catalog(
            conn,
            spec.name,
            schema=schema or conn.execute(sa.text("SELECT current_schema()")).scalar_one(),
        )
        if dialect_name == 'postgresql'
        else {}
    )

    for uq_spec in spec.unique_constraints:
        if uq_spec.name is not None:
            found_named = any(
                uq.get('name') == uq_spec.name and tuple(uq.get('column_names') or ()) == uq_spec.columns
                for uq in actual_uniques
            )
            if not found_named:
                raise RuntimeError(
                    f"Baseline table '{spec.name}': missing expected unique constraint "
                    f"'{uq_spec.name}' on {uq_spec.columns}."
                )
        else:
            if dialect_name == 'postgresql':
                has_unconditional_uq_constraint = any(
                    tuple(uq.get('column_names') or ()) == uq_spec.columns
                    and _pg_index_matches_unconditional(
                        pg_catalog_meta.get(uq.get('name', '')),
                        uq_spec.columns,
                        True,
                    ) is None
                    for uq in actual_uniques
                )
                has_unconditional_uq_index = any(
                    _pg_index_matches_unconditional(pg_meta, uq_spec.columns, True) is None
                    and (
                        idx_by_name.get(pg_meta.name) is None
                        or _index_metadata_is_unconditional(idx_by_name[pg_meta.name])
                    )
                    for pg_meta in pg_catalog_meta.values()
                )
                found_cols = has_unconditional_uq_constraint or has_unconditional_uq_index
            else:
                found_cols = (uq_spec.columns in sqlite_uniques)

            if not found_cols:
                raise RuntimeError(
                    f"Baseline table '{spec.name}': missing expected unconditional unique constraint "
                    f"on {uq_spec.columns}."
                )

    # Unconditional ordered indexes
    for idx_spec in spec.indexes:
        actual_idx = idx_by_name.get(idx_spec.name)
        if actual_idx is None:
            raise RuntimeError(
                f"Baseline table '{spec.name}': missing expected index '{idx_spec.name}' "
                f"on {idx_spec.columns} (unique={idx_spec.unique})."
            )
        _validate_index_unconditional(
            spec.name,
            idx_spec,
            actual_idx,
            dialect_name,
            sqlite_catalog,
            pg_catalog_meta,
        )


def _preflight_validate_existing_objects(conn, insp, existing_tables: set[str], schema: str | None) -> None:
    """
    Validate ALL existing PostgreSQL enums and ALL pre-existing baseline tables
    before any DDL creates missing enums or tables.
    """
    _validate_existing_pg_enums(conn, target_schema=schema)

    for table_spec in _BASELINE_SCHEMA_SPEC:
        if table_spec.name in existing_tables:
            _validate_existing_table(conn, insp, table_spec, conn.dialect.name, schema=schema)


def _enum_type(conn, enum_name: str, values: tuple[str, ...], target_schema: str | None = None) -> sa.Enum:
    """
    Construct a dialect-appropriate Enum column type.

    In online PostgreSQL mode, ``target_schema`` (the active creation schema) is
    always qualified explicitly so ``search_path`` fallback schemas can never
    shadow or hijack the enum type definition.
    """
    if conn.dialect.name == 'postgresql':
        if context.is_offline_mode():
            return postgresql.ENUM(*values, name=enum_name)
        schema_name = target_schema or conn.execute(sa.text("SELECT current_schema()")).scalar_one()
        exists_in_schema = conn.execute(
            sa.text(
                "SELECT 1 "
                "FROM pg_catalog.pg_type t "
                "JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = :schema AND t.typname = :typname"
            ),
            {"schema": schema_name, "typname": enum_name},
        ).scalar()
        if not exists_in_schema:
            postgresql.ENUM(*values, name=enum_name, schema=schema_name).create(conn, checkfirst=False)
        return postgresql.ENUM(*values, name=enum_name, schema=schema_name, create_type=False)
    return sa.Enum(*values, name=enum_name)


def upgrade() -> None:
    conn = op.get_bind()
    active_schema: str | None = None
    if context.is_offline_mode():
        existing_tables: set[str] = set()
    else:
        insp = sa.inspect(conn)
        active_schema = (
            conn.execute(sa.text("SELECT current_schema()")).scalar_one()
            if conn.dialect.name == 'postgresql'
            else None
        )
        existing_tables = set(insp.get_table_names(schema=active_schema))
        _preflight_validate_existing_objects(conn, insp, existing_tables, schema=active_schema)

    # 1. users
    if 'users' not in existing_tables:
        user_role_enum = _enum_type(conn, 'user_role', ('BUYER', 'SELLER'), target_schema=active_schema)
        op.create_table(
            'users',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('email', sa.String(length=254), nullable=False),
            sa.Column('display_name', sa.String(length=64), nullable=False),
            sa.Column('hashed_password', sa.String(length=128), nullable=False),
            sa.Column('primary_role', user_role_enum, nullable=False),
            sa.Column('wallet_address', sa.String(length=42), nullable=True),
            sa.Column('is_active', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('wallet_address'),
        )
        op.create_index(op.f('ix_users_display_name'), 'users', ['display_name'], unique=False)
        op.create_index(op.f('ix_users_email'), 'users', ['email'], unique=True)

    # 2. requirements (legacy pre-V3 schema; V3 columns added in 20261124_0001)
    if 'requirements' not in existing_tables:
        requirement_status_enum = _enum_type(
            conn, 'requirement_status', ('ACTIVE', 'CLOSED', 'CANCELLED'), target_schema=active_schema
        )
        op.create_table(
            'requirements',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('buyer_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('title', sa.String(length=256), nullable=False),
            sa.Column('description', sa.Text(), nullable=False),
            sa.Column('category', sa.String(length=128), nullable=False),
            sa.Column('keywords', sa.Text(), nullable=True),
            sa.Column('budget_min', sa.Numeric(precision=20, scale=8), nullable=True),
            sa.Column('budget_max', sa.Numeric(precision=20, scale=8), nullable=True),
            sa.Column('status', requirement_status_enum, nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['buyer_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_requirements_buyer_id'), 'requirements', ['buyer_id'], unique=False)
        op.create_index('ix_requirements_buyer_status', 'requirements', ['buyer_id', 'status'], unique=False)
        op.create_index(op.f('ix_requirements_category'), 'requirements', ['category'], unique=False)
        op.create_index('ix_requirements_status_created', 'requirements', ['status', 'created_at'], unique=False)

    # 3. offers (legacy pre-V3 schema; V3 columns added in 20261124_0001)
    if 'offers' not in existing_tables:
        offer_status_enum = _enum_type(
            conn, 'offer_status', ('PENDING', 'ACCEPTED', 'REJECTED', 'WITHDRAWN'), target_schema=active_schema
        )
        op.create_table(
            'offers',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('requirement_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('seller_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('price_eth', sa.Numeric(precision=20, scale=8), nullable=False),
            sa.Column('delivery_deadline', sa.Integer(), nullable=False),
            sa.Column('terms', sa.Text(), nullable=False),
            sa.Column('status', offer_status_enum, nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['requirement_id'], ['requirements.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['seller_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_offers_requirement_id'), 'offers', ['requirement_id'], unique=False)
        op.create_index('ix_offers_requirement_status', 'offers', ['requirement_id', 'status'], unique=False)
        op.create_index(op.f('ix_offers_seller_id'), 'offers', ['seller_id'], unique=False)
        op.create_index('ix_offers_seller_status', 'offers', ['seller_id', 'status'], unique=False)

    # 4. escrow_deals (legacy pre-20261123/pre-V3 schema; contract identity added in 20261123_0001, V3 in 20261124_0001)
    if 'escrow_deals' not in existing_tables:
        escrow_state_enum = _enum_type(
            conn,
            'escrow_state',
            ('FUNDED', 'CONFIRMED', 'RELEASED', 'REFUNDED', 'CANCELLED', 'DISPUTED', 'RESOLVED'),
            target_schema=active_schema,
        )
        op.create_table(
            'escrow_deals',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('offer_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('buyer_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('seller_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('chain_deal_id', sa.Integer(), nullable=True),
            sa.Column('fund_tx_hash', sa.String(length=66), nullable=True),
            sa.Column('amount_eth', sa.Numeric(precision=20, scale=8), nullable=False),
            sa.Column('deadline_ts', sa.Integer(), nullable=False),
            sa.Column('agreement_hash', sa.String(length=66), nullable=True),
            sa.Column('on_chain_state', escrow_state_enum, nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['offer_id'], ['offers.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['buyer_id'], ['users.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['seller_id'], ['users.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('offer_id'),
            sa.UniqueConstraint('chain_deal_id'),
            sa.UniqueConstraint('fund_tx_hash'),
        )
        op.create_index(op.f('ix_escrow_deals_buyer_id'), 'escrow_deals', ['buyer_id'], unique=False)
        op.create_index(op.f('ix_escrow_deals_seller_id'), 'escrow_deals', ['seller_id'], unique=False)

    # 5. conversations
    if 'conversations' not in existing_tables:
        op.create_table(
            'conversations',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('initiator_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('recipient_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('offer_id', sa.Uuid(as_uuid=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['initiator_id'], ['users.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['recipient_id'], ['users.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['offer_id'], ['offers.id'], ondelete='SET NULL'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('initiator_id', 'recipient_id', name='uq_conversation_pair'),
        )
        op.create_index('ix_conversations_initiator', 'conversations', ['initiator_id'], unique=False)
        op.create_index('ix_conversations_recipient', 'conversations', ['recipient_id'], unique=False)

    # 6. reports
    if 'reports' not in existing_tables:
        report_status_enum = _enum_type(
            conn, 'report_status', ('OPEN', 'REVIEWED', 'RESOLVED', 'DISMISSED'), target_schema=active_schema
        )
        op.create_table(
            'reports',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('reporter_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('reported_user_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('reason', sa.String(length=1024), nullable=False),
            sa.Column('status', report_status_enum, nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['reporter_id'], ['users.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['reported_user_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_reports_reported_user', 'reports', ['reported_user_id'], unique=False)
        op.create_index(op.f('ix_reports_reporter_id'), 'reports', ['reporter_id'], unique=False)
        op.create_index('ix_reports_status', 'reports', ['status'], unique=False)

    # 7. blocks
    if 'blocks' not in existing_tables:
        op.create_table(
            'blocks',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('blocker_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('blocked_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['blocker_id'], ['users.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['blocked_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('blocker_id', 'blocked_id', name='uq_block_pair'),
        )
        op.create_index(op.f('ix_blocks_blocked_id'), 'blocks', ['blocked_id'], unique=False)
        op.create_index(op.f('ix_blocks_blocker_id'), 'blocks', ['blocker_id'], unique=False)


def downgrade() -> None:
    conn = op.get_bind()
    active_schema: str | None = None
    if context.is_offline_mode():
        existing_tables = {
            'blocks',
            'reports',
            'conversations',
            'escrow_deals',
            'offers',
            'requirements',
            'users',
        }
    else:
        insp = sa.inspect(conn)
        active_schema = (
            conn.execute(sa.text("SELECT current_schema()")).scalar_one()
            if conn.dialect.name == 'postgresql'
            else None
        )
        existing_tables = set(insp.get_table_names(schema=active_schema))

    # Drop in strict reverse foreign-key dependency order
    if 'blocks' in existing_tables:
        op.drop_index(op.f('ix_blocks_blocker_id'), table_name='blocks')
        op.drop_index(op.f('ix_blocks_blocked_id'), table_name='blocks')
        op.drop_table('blocks')

    if 'reports' in existing_tables:
        op.drop_index('ix_reports_status', table_name='reports')
        op.drop_index(op.f('ix_reports_reporter_id'), table_name='reports')
        op.drop_index('ix_reports_reported_user', table_name='reports')
        op.drop_table('reports')

    if 'conversations' in existing_tables:
        op.drop_index('ix_conversations_recipient', table_name='conversations')
        op.drop_index('ix_conversations_initiator', table_name='conversations')
        op.drop_table('conversations')

    if 'escrow_deals' in existing_tables:
        op.drop_index(op.f('ix_escrow_deals_seller_id'), table_name='escrow_deals')
        op.drop_index(op.f('ix_escrow_deals_buyer_id'), table_name='escrow_deals')
        op.drop_table('escrow_deals')

    if 'offers' in existing_tables:
        op.drop_index('ix_offers_seller_status', table_name='offers')
        op.drop_index(op.f('ix_offers_seller_id'), table_name='offers')
        op.drop_index('ix_offers_requirement_status', table_name='offers')
        op.drop_index(op.f('ix_offers_requirement_id'), table_name='offers')
        op.drop_table('offers')

    if 'requirements' in existing_tables:
        op.drop_index('ix_requirements_status_created', table_name='requirements')
        op.drop_index(op.f('ix_requirements_category'), table_name='requirements')
        op.drop_index('ix_requirements_buyer_status', table_name='requirements')
        op.drop_index(op.f('ix_requirements_buyer_id'), table_name='requirements')
        op.drop_table('requirements')

    if 'users' in existing_tables:
        op.drop_index(op.f('ix_users_email'), table_name='users')
        op.drop_index(op.f('ix_users_display_name'), table_name='users')
        op.drop_table('users')

    if conn.dialect.name == 'postgresql':
        if context.is_offline_mode():
            for enum_name, _ in reversed(_ENUM_DEFINITIONS):
                postgresql.ENUM(name=enum_name).drop(conn, checkfirst=False)
        else:
            schema_name = active_schema or conn.execute(sa.text("SELECT current_schema()")).scalar_one()
            for enum_name, _ in reversed(_ENUM_DEFINITIONS):
                exists_in_schema = conn.execute(
                    sa.text(
                        "SELECT 1 "
                        "FROM pg_catalog.pg_type t "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace "
                        "WHERE n.nspname = :schema AND t.typname = :typname"
                    ),
                    {"schema": schema_name, "typname": enum_name},
                ).scalar()
                if exists_in_schema:
                    postgresql.ENUM(name=enum_name, schema=schema_name).drop(conn, checkfirst=False)
