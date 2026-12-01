"""Add agreement amendment and deadline extension tables for V3 lifecycle.

Revision ID: 20261130_0001
Revises: 20261124_0001
Create Date: 2026-11-30 13:00:00.000000

Mandatory safeguards implemented:
- Full dialect-agnostic batch migrations compatible with SQLite and PostgreSQL.
- Immutability preservation: original funding agreement hashes are never overwritten by extensions.
- Replay prevention: unique constraints on nonces and sequential agreement versions.
- Downgrade guards: aborts if active amendments or executed extensions exist.
"""
from __future__ import annotations

from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '20261130_0001'
down_revision: Union[str, None] = '20261124_0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    tables = insp.get_table_names()

    # 1. agreement_amendments table
    if 'agreement_amendments' not in tables:
        op.create_table(
            'agreement_amendments',
            sa.Column('id', sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4),
            sa.Column('deal_id', sa.Uuid(as_uuid=True), sa.ForeignKey('escrow_deals.id', ondelete='CASCADE'), nullable=False),
            sa.Column('agreement_version', sa.Integer(), nullable=False),
            sa.Column('previous_agreement_hash', sa.String(length=66), nullable=False),
            sa.Column('agreement_hash', sa.String(length=66), nullable=False),
            sa.Column('token_address', sa.String(length=42), nullable=False),
            sa.Column('token_symbol', sa.String(length=10), nullable=False, server_default='ETH'),
            sa.Column('token_decimals', sa.Integer(), nullable=False, server_default='18'),
            sa.Column('amount_base_units', sa.String(length=78), nullable=False),
            sa.Column('amount_eth', sa.Numeric(precision=20, scale=8), nullable=False),
            sa.Column('fee_bps', sa.Integer(), nullable=False),
            sa.Column('treasury_address', sa.String(length=42), nullable=False),
            sa.Column('delivery_deadline', sa.Integer(), nullable=False),
            sa.Column('chain_id', sa.Integer(), nullable=False),
            sa.Column('contract_address', sa.String(length=42), nullable=False),
            sa.Column('contract_version', sa.String(length=8), nullable=False, server_default='v3'),
            sa.Column('status', sa.String(length=20), nullable=False, server_default='PROPOSED'),
            sa.Column('registration_tx_hash', sa.String(length=66), unique=True, nullable=True),
            sa.Column('registered_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('deal_id', 'agreement_version', name='uq_amendment_deal_version'),
        )
        op.create_index('ix_agreement_amendments_deal', 'agreement_amendments', ['deal_id'])
        op.create_index('ix_agreement_amendments_hash', 'agreement_amendments', ['agreement_hash'])
        op.create_index('ix_agreement_amendments_status', 'agreement_amendments', ['status'])

    # 2. deadline_extension_challenges table
    if 'deadline_extension_challenges' not in tables:
        op.create_table(
            'deadline_extension_challenges',
            sa.Column('id', sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4),
            sa.Column('deal_id', sa.Uuid(as_uuid=True), sa.ForeignKey('escrow_deals.id', ondelete='CASCADE'), nullable=False),
            sa.Column('user_id', sa.Uuid(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('party_role', sa.String(length=16), nullable=False),
            sa.Column('wallet_address', sa.String(length=42), nullable=False),
            sa.Column('chain_deal_id', sa.Integer(), nullable=False),
            sa.Column('deal_uuid_hash', sa.String(length=66), nullable=False),
            sa.Column('agreement_hash', sa.String(length=66), nullable=False),
            sa.Column('current_deadline', sa.Integer(), nullable=False),
            sa.Column('new_deadline', sa.Integer(), nullable=False),
            sa.Column('chain_id', sa.Integer(), nullable=False),
            sa.Column('contract_address', sa.String(length=42), nullable=False),
            sa.Column('nonce', sa.String(length=64), unique=True, nullable=False),
            sa.Column('deadline', sa.Integer(), nullable=False),
            sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index('ix_deadline_extension_challenges_deal', 'deadline_extension_challenges', ['deal_id'])
        op.create_index('ix_deadline_extension_challenges_user', 'deadline_extension_challenges', ['user_id'])
        op.create_index('ix_deadline_extension_challenges_wallet', 'deadline_extension_challenges', ['wallet_address'])
        op.create_index('ix_deadline_extension_challenges_nonce', 'deadline_extension_challenges', ['nonce'], unique=True)

    # 3. deadline_extension_consents table
    if 'deadline_extension_consents' not in tables:
        op.create_table(
            'deadline_extension_consents',
            sa.Column('id', sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4),
            sa.Column('deal_id', sa.Uuid(as_uuid=True), sa.ForeignKey('escrow_deals.id', ondelete='CASCADE'), nullable=False),
            sa.Column('user_id', sa.Uuid(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('party_role', sa.String(length=16), nullable=False),
            sa.Column('signer_wallet', sa.String(length=42), nullable=False),
            sa.Column('chain_deal_id', sa.Integer(), nullable=False),
            sa.Column('deal_uuid_hash', sa.String(length=66), nullable=False),
            sa.Column('agreement_hash', sa.String(length=66), nullable=False),
            sa.Column('current_deadline', sa.Integer(), nullable=False),
            sa.Column('new_deadline', sa.Integer(), nullable=False),
            sa.Column('chain_id', sa.Integer(), nullable=False),
            sa.Column('contract_address', sa.String(length=42), nullable=False),
            sa.Column('nonce', sa.String(length=64), nullable=False),
            sa.Column('signature', sa.String(length=132), nullable=False),
            sa.Column('deadline', sa.Integer(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('deal_id', 'party_role', 'new_deadline', name='uq_extension_deal_party_deadline'),
        )
        op.create_index('ix_deadline_extension_consents_deal', 'deadline_extension_consents', ['deal_id'])
        op.create_index('ix_deadline_extension_consents_user', 'deadline_extension_consents', ['user_id'])
        op.create_index('ix_deadline_extension_consents_nonce', 'deadline_extension_consents', ['nonce'], unique=True)

    # 4. deadline_extensions table
    if 'deadline_extensions' not in tables:
        op.create_table(
            'deadline_extensions',
            sa.Column('id', sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4),
            sa.Column('deal_id', sa.Uuid(as_uuid=True), sa.ForeignKey('escrow_deals.id', ondelete='CASCADE'), nullable=False),
            sa.Column('chain_deal_id', sa.Integer(), nullable=False),
            sa.Column('deal_uuid_hash', sa.String(length=66), nullable=False),
            sa.Column('agreement_hash', sa.String(length=66), nullable=False),
            sa.Column('old_deadline', sa.Integer(), nullable=False),
            sa.Column('new_deadline', sa.Integer(), nullable=False),
            sa.Column('chain_id', sa.Integer(), nullable=False),
            sa.Column('contract_address', sa.String(length=42), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False, server_default='EXECUTED'),
            sa.Column('extension_tx_hash', sa.String(length=66), unique=True, nullable=True),
            sa.Column('executed_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('deal_id', 'new_deadline', name='uq_deadline_extension_deal_new_deadline'),
        )
        op.create_index('ix_deadline_extensions_deal', 'deadline_extensions', ['deal_id'])
        op.create_index('ix_deadline_extensions_status', 'deadline_extensions', ['status'])


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    tables = insp.get_table_names()

    # Safety guards: Check if any executed extensions or registered amendments exist
    if 'deadline_extensions' in tables:
        ext_count = conn.execute(sa.text("SELECT COUNT(*) FROM deadline_extensions")).scalar()
        if ext_count and ext_count > 0:
            raise RuntimeError(f"Downgrade aborted: {ext_count} executed deadline extension records exist.")

    if 'agreement_amendments' in tables:
        amend_count = conn.execute(sa.text("SELECT COUNT(*) FROM agreement_amendments WHERE status = 'REGISTERED'")).scalar()
        if amend_count and amend_count > 0:
            raise RuntimeError(f"Downgrade aborted: {amend_count} registered agreement amendment records exist.")

    # Drop tables cleanly
    for tbl in [
        'deadline_extensions',
        'deadline_extension_consents',
        'deadline_extension_challenges',
        'agreement_amendments',
    ]:
        if tbl in tables:
            op.drop_table(tbl)
