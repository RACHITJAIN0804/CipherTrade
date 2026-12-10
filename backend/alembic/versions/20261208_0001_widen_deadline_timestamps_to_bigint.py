"""Widen persisted Unix timestamp and deadline columns from Integer to BigInteger.

Revision ID: 20261208_0001
Revises: 20261130_0001
Create Date: 2026-12-08 12:30:00.000000

Safeguards implemented:
- Forward-only non-destructive schema widening across SQLite (batch_alter_table) and PostgreSQL (ALTER TYPE BIGINT).
- Preserves nullability, foreign keys, unique constraints, indexes, and existing row data.
- Safe downgrade guard aborts if any stored deadline exceeds signed 32-bit PostgreSQL INTEGER max (2147483647).
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa

revision: str = '20261208_0001'
down_revision: Union[str, None] = '20261130_0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PG_INT32_MAX = (1 << 31) - 1  # 2147483647

# All persisted Unix timestamp / deadline columns mapped to SQLAlchemy models:
_DEADLINE_COLUMNS_BY_TABLE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('offers', ('delivery_deadline',)),
    ('escrow_deals', ('deadline_ts',)),
    ('agreement_consent_challenges', ('deadline',)),
    ('agreement_consents', ('deadline',)),
    ('agreement_amendments', ('delivery_deadline',)),
    ('deadline_extension_challenges', ('current_deadline', 'new_deadline', 'deadline')),
    ('deadline_extension_consents', ('current_deadline', 'new_deadline', 'deadline')),
    ('deadline_extensions', ('old_deadline', 'new_deadline')),
)


def upgrade() -> None:
    if context.is_offline_mode():
        for table_name, columns in _DEADLINE_COLUMNS_BY_TABLE:
            with op.batch_alter_table(table_name) as batch_op:
                for col_name in columns:
                    batch_op.alter_column(
                        col_name,
                        existing_type=sa.Integer(),
                        type_=sa.BigInteger(),
                        existing_nullable=False,
                        nullable=False,
                    )
        return

    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    for table_name, columns in _DEADLINE_COLUMNS_BY_TABLE:
        if table_name not in existing_tables:
            continue
        col_map = {col['name']: col for col in insp.get_columns(table_name)}
        target_cols = [c for c in columns if c in col_map]
        if not target_cols:
            continue
        with op.batch_alter_table(table_name) as batch_op:
            for col_name in target_cols:
                nullable = bool(col_map[col_name].get('nullable', False))
                batch_op.alter_column(
                    col_name,
                    existing_type=sa.Integer(),
                    type_=sa.BigInteger(),
                    existing_nullable=nullable,
                    nullable=nullable,
                )


def downgrade() -> None:
    if context.is_offline_mode():
        for table_name, columns in reversed(_DEADLINE_COLUMNS_BY_TABLE):
            with op.batch_alter_table(table_name) as batch_op:
                for col_name in columns:
                    batch_op.alter_column(
                        col_name,
                        existing_type=sa.BigInteger(),
                        type_=sa.Integer(),
                        existing_nullable=False,
                        nullable=False,
                    )
        return

    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    # Safety check: refuse narrowing if any persisted value exceeds 32-bit INT4 max
    for table_name, columns in _DEADLINE_COLUMNS_BY_TABLE:
        if table_name not in existing_tables:
            continue
        col_map = {col['name']: col for col in insp.get_columns(table_name)}
        for col_name in columns:
            if col_name not in col_map:
                continue
            max_val = conn.execute(sa.text(f"SELECT MAX({col_name}) FROM {table_name}")).scalar()
            if max_val is not None and int(max_val) > _PG_INT32_MAX:
                raise RuntimeError(
                    f"Downgrade aborted: {table_name}.{col_name} contains value {max_val} > INT32 max ({_PG_INT32_MAX})."
                )

    for table_name, columns in reversed(_DEADLINE_COLUMNS_BY_TABLE):
        if table_name not in existing_tables:
            continue
        col_map = {col['name']: col for col in insp.get_columns(table_name)}
        target_cols = [c for c in columns if c in col_map]
        if not target_cols:
            continue
        with op.batch_alter_table(table_name) as batch_op:
            for col_name in target_cols:
                nullable = bool(col_map[col_name].get('nullable', False))
                batch_op.alter_column(
                    col_name,
                    existing_type=sa.BigInteger(),
                    type_=sa.Integer(),
                    existing_nullable=nullable,
                    nullable=nullable,
                )
