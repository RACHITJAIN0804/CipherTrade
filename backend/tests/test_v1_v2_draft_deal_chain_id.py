"""
Focused regression tests for Phase 6.2.2.3.10.40 (PG16-39-01):
V1/V2 draft deal chain_id persistence, idempotent retry, collision recovery,
genuine mismatch protection, and V3 regression protection.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from web3 import Web3

from app.config import get_settings
from app.core.database import Base
from app.core.token_registry import (
    CHAIN_ID_ANVIL,
    CHAIN_ID_SEPOLIA,
    ETH_SENTINEL_ADDRESS,
    TrustLevel,
    UnsupportedChainError,
    get_token_registry,
)
from app.models.models import (
    EscrowDeal,
    Offer,
    OfferStatus,
    Requirement,
    RequirementStatus,
    User,
    UserRole,
)
from app.schemas.escrow import EscrowDealCreate
from app.services import escrow_service

TEST_V1_CONTRACT = Web3.to_checksum_address("0x5FbDB2315678afecb367f032d93F642f64180aa3")
TEST_V2_CONTRACT = Web3.to_checksum_address("0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512")
TEST_V3_CONTRACT = Web3.to_checksum_address("0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0")
TEST_USDC_CONTRACT = Web3.to_checksum_address("0xCf7Ed3AccA5a467e9e704C703E8D87F634fB0Fc9")
TEST_USDT_CONTRACT = Web3.to_checksum_address("0xDc64a140Aa3E981100a9becA4E685f962f0cF6C9")
TEST_TREASURY = Web3.to_checksum_address("0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65")

BUYER_WALLET = Web3.to_checksum_address("0x70997970C51812dc3A010C7d01b50e0d17dc79C8")
SELLER_WALLET = Web3.to_checksum_address("0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC")


@pytest.fixture(autouse=True)
def _configure_chain_test_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    monkeypatch.setattr(settings, "escrow_contract_address", TEST_V1_CONTRACT)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", TEST_V2_CONTRACT)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", TEST_V3_CONTRACT)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", TEST_V3_CONTRACT)
    monkeypatch.setattr(settings, "anvil_usdc_contract_address", TEST_USDC_CONTRACT)
    monkeypatch.setattr(settings, "anvil_usdt_contract_address", TEST_USDT_CONTRACT)
    monkeypatch.setattr(settings, "treasury_address", TEST_TREASURY)
    monkeypatch.setattr(settings, "platform_fee_bps", 250)

    registry = get_token_registry()
    registry.refresh_registry()
    for token in registry.get_all_tokens(CHAIN_ID_ANVIL):
        registry._tokens[(CHAIN_ID_ANVIL, token.symbol)] = token.with_verification(
            trust_level=TrustLevel.VERIFIED,
            on_chain_allowed=True,
            is_funding_permitted=token.operator_funding_permitted,
        )


async def _seed_accepted_eth_offer(
    db: AsyncSession,
    *,
    offer_chain_id: int | None = CHAIN_ID_ANVIL,
    currency: str = "ETH",
    amount: Decimal = Decimal("1.50000000"),
) -> tuple[User, User, Requirement, Offer]:
    suffix = uuid.uuid4().hex[:8]
    buyer_addr = Web3.to_checksum_address("0x" + (uuid.uuid4().hex + uuid.uuid4().hex)[:40])
    seller_addr = Web3.to_checksum_address("0x" + (uuid.uuid4().hex + uuid.uuid4().hex)[:40])
    buyer = User(
        email=f"buyer_{suffix}@example.com",
        display_name=f"Buyer_{suffix}",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=buyer_addr,
    )
    seller = User(
        email=f"seller_{suffix}@example.com",
        display_name=f"Seller_{suffix}",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=seller_addr,
    )
    db.add_all([buyer, seller])
    await db.flush()

    req = Requirement(
        buyer_id=buyer.id,
        title=f"Req {suffix}",
        description="Chain ID draft deal test",
        category="testing",
        currency=currency,
        token_decimals=6 if currency in ("USDC", "USDT") else 18,
        chain_id=offer_chain_id,
        status=RequirementStatus.ACTIVE,
    )
    db.add(req)
    await db.flush()

    decs = 6 if currency in ("USDC", "USDT") else 18
    bu_str = str(int(amount * (10**decs)))
    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=amount,
        currency=currency,
        token_decimals=decs,
        chain_id=offer_chain_id,
        price_base_units=bu_str,
        delivery_deadline=int(time.time()) + 86400,
        terms="Deliver exact artifacts",
        status=OfferStatus.ACCEPTED,
    )
    db.add(offer)
    await db.flush()
    return buyer, seller, req, offer


def _bypass_initial_draft_select_once(session: AsyncSession, monkeypatch) -> None:
    """Force the pre-insert SELECT idempotency check to miss once so INSERT hits UNIQUE constraint."""
    orig_execute = session.execute
    missed = False

    async def _wrapped_execute(stmt, *args, **kwargs):
        nonlocal missed
        if not missed and hasattr(stmt, "is_select") and "from escrow_deals" in str(stmt).lower():
            missed = True
            mock_res = MagicMock()
            mock_res.scalar_one_or_none.return_value = None
            return mock_res
        return await orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(session, "execute", _wrapped_execute)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_a_b_legacy_draft_persists_chain_id_and_retries_idempotently(
    db_session: AsyncSession, version: str
):
    """Sections 5A & 5B: New V1 and V2 drafts persist resolved chain_id and return idempotently."""
    buyer, seller, _, offer = await _seed_accepted_eth_offer(db_session, offer_chain_id=None)

    deal1 = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=buyer, explicit_version=version
    )
    await db_session.commit()

    persisted = (
        await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))
    ).scalar_one()
    assert persisted.id == deal1.id
    assert persisted.contract_version == version
    assert persisted.chain_id == CHAIN_ID_ANVIL

    # Sequential idempotent retry by seller must return the exact same deal without error
    deal2 = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=seller, explicit_version=version
    )
    assert deal2.id == deal1.id
    assert deal2.chain_id == CHAIN_ID_ANVIL

    deal_count = (
        await db_session.execute(select(func.count()).select_from(EscrowDeal).where(EscrowDeal.offer_id == offer.id))
    ).scalar_one()
    assert deal_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_a_b_create_escrow_deal_record_legacy_persists_chain_id_and_interop_with_draft(
    db_session: AsyncSession, version: str
):
    """Direct create_escrow_deal_record for V1/V2 persists chain_id and interoperates with get_or_create_draft_deal."""
    buyer, seller, _, offer = await _seed_accepted_eth_offer(db_session, offer_chain_id=CHAIN_ID_ANVIL)

    deal = await escrow_service.create_escrow_deal_record(
        db_session,
        buyer.id,
        seller.id,
        EscrowDealCreate(offer_id=offer.id, contract_version=version),
    )
    assert deal.contract_version == version
    assert deal.chain_id == CHAIN_ID_ANVIL

    fetched = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=seller, explicit_version=version
    )
    assert fetched.id == deal.id
    assert fetched.chain_id == CHAIN_ID_ANVIL


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_c_d_four_worker_legacy_draft_collision_converges_cleanly(
    tmp_path, monkeypatch, version: str
):
    """
    Sections 5C & 5D: Four independent sessions racing on V1/V2 draft creation
    converge on the exact same deal ID after real UNIQUE constraint collisions without chain-ID mismatch errors.
    """
    db_file = tmp_path / f"race_{version}.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as seed_sess:
            buyer, seller, _, offer = await _seed_accepted_eth_offer(
                seed_sess, offer_chain_id=CHAIN_ID_ANVIL
            )
            buyer_id = buyer.id
            seller_id = seller.id
            offer_id = offer.id
            await seed_sess.commit()

        # Worker 0 creates and commits the winning V1/V2 draft deal first; workers 1..3 execute
        # real savepoint INSERTs against the UNIQUE offer_id constraint by bypassing their pre-check SELECT.
        async with factory() as w0_sess:
            w0_buyer = await w0_sess.get(User, buyer_id)
            winner = await escrow_service.get_or_create_draft_deal(
                w0_sess, offer_id, requesting_user=w0_buyer, explicit_version=version
            )
            await w0_sess.commit()
            winner_id = winner.id

        barrier = asyncio.Barrier(3)

        async def _loser_worker(idx: int) -> uuid.UUID:
            actor_id = seller_id if idx % 2 else buyer_id
            async with factory() as ws:
                actor = await ws.get(User, actor_id)
                _bypass_initial_draft_select_once(ws, monkeypatch)
                await barrier.wait()
                recovered = await escrow_service.get_or_create_draft_deal(
                    ws, offer_id, requesting_user=actor, explicit_version=version
                )
                await ws.commit()
                return recovered.id

        loser_ids = await asyncio.gather(*(_loser_worker(i) for i in range(3)))
        assert all(did == winner_id for did in loser_ids)

        async with factory() as verify_sess:
            rows = (
                await verify_sess.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))
            ).scalars().all()
            assert len(rows) == 1
            assert rows[0].id == winner_id
            assert rows[0].contract_version == version
            assert rows[0].chain_id == CHAIN_ID_ANVIL
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_e_genuine_chain_id_mismatch_and_unsupported_chain_rejected(
    db_session: AsyncSession, version: str
):
    """Section 5E: Genuine conflicting chain_id (including NULL vs 31337 or Sepolia vs Anvil) still fails closed."""
    buyer, seller, _, offer_wrong_cid = await _seed_accepted_eth_offer(
        db_session, offer_chain_id=CHAIN_ID_ANVIL
    )
    # Persist a deal on Sepolia (11155111) while offer & settings resolve to Anvil (31337)
    conflicting = EscrowDeal(
        offer_id=offer_wrong_cid.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        chain_id=CHAIN_ID_SEPOLIA,
        amount_eth=Decimal("1.50000000"),
        token_symbol="ETH",
        token_decimals=18,
        amount_base_units="1500000000000000000",
        deadline_ts=offer_wrong_cid.delivery_deadline,
        agreement_hash="0x" + "11" * 32,
        contract_version=version,
    )
    db_session.add(conflicting)
    await db_session.commit()

    with pytest.raises(ValueError, match="Conflicting draft deal: chain ID mismatch"):
        await escrow_service.get_or_create_draft_deal(
            db_session, offer_wrong_cid.id, requesting_user=buyer, explicit_version=version
        )

    # Historical NULL chain_id row is also rejected by strict draft-deal identity validation
    b_null, s_null, _, offer_null_cid = await _seed_accepted_eth_offer(
        db_session, offer_chain_id=CHAIN_ID_ANVIL
    )
    db_session.add(
        EscrowDeal(
            offer_id=offer_null_cid.id,
            buyer_id=b_null.id,
            seller_id=s_null.id,
            chain_id=None,
            amount_eth=Decimal("1.50000000"),
            token_symbol="ETH",
            token_decimals=18,
            amount_base_units="1500000000000000000",
            deadline_ts=offer_null_cid.delivery_deadline,
            agreement_hash="0x" + "22" * 32,
            contract_version=version,
        )
    )
    await db_session.commit()
    with pytest.raises(ValueError, match="Conflicting draft deal: chain ID mismatch"):
        await escrow_service.get_or_create_draft_deal(
            db_session, offer_null_cid.id, requesting_user=b_null, explicit_version=version
        )

    # Unsupported chain ID on offer must also fail closed rather than persisting invalid chain_id
    b_bad, _, _, bad_offer = await _seed_accepted_eth_offer(db_session, offer_chain_id=999999)
    with pytest.raises(UnsupportedChainError, match="Unsupported deal chain_id"):
        await escrow_service.get_or_create_draft_deal(
            db_session, bad_offer.id, requesting_user=b_bad, explicit_version=version
        )


@pytest.mark.asyncio
async def test_f_unrelated_unique_violation_rejected_and_savepoint_preserves_outer_write(
    db_session: AsyncSession, monkeypatch
):
    """Section 5F: Offer collision preserves staged outer writes; unrelated PostgreSQL 23505 re-raises IntegrityError."""
    buyer, seller, _, offer = await _seed_accepted_eth_offer(db_session, offer_chain_id=CHAIN_ID_ANVIL)
    winner = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=buyer, explicit_version="v1"
    )
    await db_session.commit()

    staged_user = User(
        email=f"staged_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Staged Outer User",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
    )
    db_session.add(staged_user)

    _bypass_initial_draft_select_once(db_session, monkeypatch)
    recovered = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=seller, explicit_version="v1"
    )
    assert recovered.id == winner.id
    assert recovered.chain_id == CHAIN_ID_ANVIL
    monkeypatch.undo()

    await db_session.commit()
    assert await db_session.get(User, staged_user.id) is not None

    # Unrelated PostgreSQL 23505 on escrow_deals_fund_tx_hash_key must NOT be classified as offer_id collision
    b_err, _, _, offer_err = await _seed_accepted_eth_offer(db_session, offer_chain_id=CHAIN_ID_ANVIL)

    class _FakePGOrig(Exception):
        def __init__(self):
            super().__init__("duplicate key value violates unique constraint escrow_deals_fund_tx_hash_key")
            self.pgcode = "23505"
            self.sqlstate = "23505"
            self.constraint_name = "escrow_deals_fund_tx_hash_key"
            self.diag = None

    class _FakeDialect:
        name = "postgresql"

    class _FakeConn:
        dialect = _FakeDialect()

    async def _fake_conn():
        return _FakeConn()

    async def _fake_flush(*args, **kwargs):
        raise IntegrityError("mock insert", {}, _FakePGOrig())

    monkeypatch.setattr(db_session, "connection", _fake_conn)
    monkeypatch.setattr(db_session, "flush", _fake_flush)

    with pytest.raises(IntegrityError, match="escrow_deals_fund_tx_hash_key"):
        await escrow_service.get_or_create_draft_deal(
            db_session, offer_err.id, requesting_user=b_err, explicit_version="v1"
        )


@pytest.mark.asyncio
async def test_g_v3_draft_creation_and_collision_regression_intact(db_session: AsyncSession, monkeypatch):
    """Section 5G: V3 USDC draft creation and collision recovery remain intact with chain_id=31337."""
    buyer, seller, _, offer = await _seed_accepted_eth_offer(
        db_session, offer_chain_id=CHAIN_ID_ANVIL, currency="USDC", amount=Decimal("25.00000000")
    )
    v3_deal = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=buyer
    )
    await db_session.commit()

    assert v3_deal.contract_version == "v3"
    assert v3_deal.contract_address == TEST_V3_CONTRACT
    assert v3_deal.chain_id == CHAIN_ID_ANVIL
    assert v3_deal.token_address == TEST_USDC_CONTRACT
    assert v3_deal.amount_base_units == "25000000"

    _bypass_initial_draft_select_once(db_session, monkeypatch)
    recovered = await escrow_service.get_or_create_draft_deal(
        db_session, offer.id, requesting_user=seller
    )
    assert recovered.id == v3_deal.id
    assert recovered.chain_id == CHAIN_ID_ANVIL
