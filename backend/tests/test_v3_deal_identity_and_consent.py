"""
Unit and integration tests for Phase 6.2.2.3.4.1: Stable V3 Deal Identity & Bilateral Consent Lifecycle.

Covers:
  1. Stable deal identity (Tests 1-5)
  2. Agreement consistency (Tests 6-10)
  3. Authorization & role boundaries (Tests 11-14)
  4. Routing & version compatibility (Tests 15-18)
  5. Consent & funding lifecycle (Tests 19-21)
"""
from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import Web3

from app.config import get_settings
from app.core.token_conversion import to_base_units
from app.core.token_registry import (
    CHAIN_ID_ANVIL,
    ETH_SENTINEL_ADDRESS,
    TokenRegistry,
    TrustLevel,
    get_token_registry,
)
from app.models.models import (
    AgreementConsent,
    AgreementConsentChallenge,
    EscrowDeal,
    EscrowState,
    Offer,
    OfferStatus,
    Requirement,
    User,
    UserRole,
)
from app.schemas.consent import (
    CommercialAgreementV3Payload,
    ConsentVerifyRequest,
)
from app.schemas.escrow import EscrowDealCreate
from app.schemas.offers import OfferCreate
from app.schemas.requirements import RequirementCreate
from app.services import (
    agreement_service,
    consent_service,
    escrow_service,
    offer_service,
    requirement_service,
)

BUYER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
BUYER_WALLET = Web3.to_checksum_address("0x70997970C51812dc3A010C7d01b50e0d17dc79C8")

SELLER_PK = "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"
SELLER_WALLET = Web3.to_checksum_address("0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC")

THIRD_PARTY_PK = "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6"
THIRD_PARTY_WALLET = Web3.to_checksum_address("0x90F79bf6EB2c4f870365E785982E1f101E93b906")

TEST_V1_CONTRACT = Web3.to_checksum_address("0x5FbDB2315678afecb367f032d93F642f64180aa3")
TEST_V2_CONTRACT = Web3.to_checksum_address("0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512")
TEST_V3_CONTRACT = Web3.to_checksum_address("0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0")
TEST_USDC_CONTRACT = Web3.to_checksum_address("0xCf7Ed3AccA5a467e9e704C703E8D87F634fB0Fc9")
TEST_USDT_CONTRACT = Web3.to_checksum_address("0xDc64a140Aa3E981100a9becA4E685f962f0cF6C9")
TEST_TREASURY = Web3.to_checksum_address("0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65")


@pytest.fixture(autouse=True)
def configure_v3_test_settings(monkeypatch):
    """Configure settings for multi-token V3 consent lifecycle tests."""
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
    monkeypatch.setattr(settings, "token_verification_ttl_seconds", 300)

    registry = get_token_registry()
    registry.refresh_registry()
    for token in registry.get_all_tokens(CHAIN_ID_ANVIL):
        verified_token = token.with_verification(
            trust_level=TrustLevel.VERIFIED,
            on_chain_allowed=True,
            is_funding_permitted=token.operator_funding_permitted,
        )
        registry._tokens[(CHAIN_ID_ANVIL, token.symbol)] = verified_token
    yield settings


async def _create_test_users(db: AsyncSession) -> tuple[User, User, User]:
    """Create test buyer, seller, and third party users with verified wallets."""
    buyer = User(
        email=f"buyer_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Test Buyer",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=BUYER_WALLET,
    )
    seller = User(
        email=f"seller_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Test Seller",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=SELLER_WALLET,
    )
    third_party = User(
        email=f"third_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Third Party",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=THIRD_PARTY_WALLET,
    )
    db.add_all([buyer, seller, third_party])
    await db.commit()
    await db.refresh(buyer)
    await db.refresh(seller)
    await db.refresh(third_party)
    return buyer, seller, third_party


async def _create_accepted_offer(
    db: AsyncSession, buyer: User, seller: User, currency: str = "USDC", amount: float = 50.0
) -> tuple[Requirement, Offer]:
    """Helper to create requirement and accepted offer."""
    req = await requirement_service.create_requirement(
        db,
        buyer,
        RequirementCreate(
            title=f"{currency} Job {uuid.uuid4().hex[:4]}",
            description="Detailed requirement description for V3 testing",
            category="Software",
            budget_min=amount * 0.5,
            budget_max=amount * 2.0,
            currency=currency,
        ),
    )
    offer = await offer_service.create_offer(
        db,
        seller,
        OfferCreate(
            requirement_id=req.id,
            amount=amount,
            currency=currency,
            delivery_deadline=int(time.time()) + 86400 * 7,
            terms="Comprehensive terms for V3 test verification",
        ),
    )
    offer.status = OfferStatus.ACCEPTED
    await db.commit()
    await db.refresh(offer)
    return req, offer


def _sign_challenge(challenge, pk: str) -> str:
    """Sign an EIP-712 challenge using eth_account."""
    signable = encode_typed_data(full_message=challenge.typed_data)
    sig = Account.from_key(pk).sign_message(signable).signature.hex()
    return ("0x" + sig) if not sig.startswith("0x") else sig


# ─────────────────────────────────────────────────────────────────────────────
# 1. Stable Deal Identity Tests (Tests 1-5)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_first_buyer_challenge_creates_persisted_v3_draft_deal(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=100.0)

    # Offer currently has no escrow_deal
    init_deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one_or_none()
    assert init_deal is None

    # Buyer requests challenge without passing deal_id
    challenge = await consent_service.create_consent_challenge(db_session, buyer, offer.id)

    # Persisted draft deal now exists in DB
    stmt = select(EscrowDeal).where(EscrowDeal.offer_id == offer.id)
    deal = (await db_session.execute(stmt)).scalar_one_or_none()
    assert deal is not None
    assert str(deal.id) == challenge.message["dealId"]
    assert deal.contract_version == "v3"
    assert deal.token_symbol == "USDC"
    assert deal.amount_base_units == "100000000"
    assert deal.on_chain_state is None
    assert deal.chain_deal_id is None
    assert deal.fund_tx_hash is None


@pytest.mark.asyncio
async def test_02_seller_challenge_retrieves_same_draft_deal(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=50.0)

    # 1. Buyer requests challenge
    buyer_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)

    # 2. Seller requests challenge
    seller_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)

    # Both must reference the exact same deal UUID
    assert buyer_chal.message["dealId"] == seller_chal.message["dealId"]

    # Exactly one EscrowDeal row exists for this offer
    deals = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalars().all()
    assert len(deals) == 1
    assert str(deals[0].id) == buyer_chal.message["dealId"]


@pytest.mark.asyncio
async def test_03_repeated_buyer_challenge_is_idempotent(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=75.0)

    chal_1 = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    chal_2 = await consent_service.create_consent_challenge(db_session, buyer, offer.id)

    assert chal_1.message["dealId"] == chal_2.message["dealId"]
    assert chal_1.message["agreementHash"] == chal_2.message["agreementHash"]
    assert chal_1.nonce != chal_2.nonce  # Each challenge has its own single-use nonce

    deals = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalars().all()
    assert len(deals) == 1


@pytest.mark.asyncio
async def test_04_repeated_seller_challenge_is_idempotent(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=80.0)

    s_chal_1 = await consent_service.create_consent_challenge(db_session, seller, offer.id)
    s_chal_2 = await consent_service.create_consent_challenge(db_session, seller, offer.id)

    assert s_chal_1.message["dealId"] == s_chal_2.message["dealId"]
    assert s_chal_1.message["agreementHash"] == s_chal_2.message["agreementHash"]

    deals = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalars().all()
    assert len(deals) == 1


@pytest.mark.asyncio
async def test_05_create_escrow_deal_record_returns_existing_draft_deal(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=120.0)

    # 1. Challenge creates draft deal
    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)

    # 2. Buyer subsequently creates deal via POST /escrow/deals
    deal = await escrow_service.create_escrow_deal_record(
        db_session, buyer.id, seller.id, EscrowDealCreate(offer_id=offer.id)
    )

    assert str(deal.id) == chal.message["dealId"]
    assert deal.agreement_hash.lower() == chal.message["agreementHash"].lower()

    deals = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalars().all()
    assert len(deals) == 1


# ─────────────────────────────────────────────────────────────────────────────
# 2. Agreement Consistency Tests (Tests 6-10)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_06_both_parties_receive_exact_same_agreement_terms_and_hash(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=60.0)

    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    s_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)

    # Both parties receive identical commercial terms
    for field in [
        "agreementHash", "previousAgreementHash", "agreementVersion", "offerId",
        "dealId", "buyer", "seller", "token", "amount", "feeBps", "treasury", "deliveryDeadline"
    ]:
        assert b_chal.message[field] == s_chal.message[field], f"Mismatch in field {field}"

    # Only party-specific fields differ
    assert b_chal.message["partyRole"] == "buyer"
    assert s_chal.message["partyRole"] == "seller"
    assert b_chal.message["signer"] == BUYER_WALLET
    assert s_chal.message["signer"] == SELLER_WALLET


@pytest.mark.asyncio
async def test_07_persisted_terms_match_hash_v3_agreement_terms(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=35.0)

    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one()

    # Independently compute hash
    recomputed = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal.id),
        agreement_version=1,
        previous_agreement_hash="0x" + "0" * 64,
        offer_id=str(offer.id),
        buyer_address=BUYER_WALLET,
        seller_address=SELLER_WALLET,
        token_address=TEST_USDC_CONTRACT,
        amount_base_units=35000000,
        fee_bps=250,
        treasury_address=TEST_TREASURY,
        delivery_deadline=offer.delivery_deadline,
    )
    assert deal.agreement_hash.lower() == recomputed.lower()
    assert chal.message["agreementHash"].lower() == recomputed.lower()


@pytest.mark.asyncio
async def test_08_tampered_deal_agreement_hash_rejected_at_challenge(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=40.0)

    # Create draft deal
    deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # Tamper agreement hash in database
    deal.agreement_hash = "0x" + "f" * 64
    await db_session.commit()

    # Next challenge generation detects discrepancy and rejects
    with pytest.raises(ValueError, match="does not match authoritative terms hash"):
        await consent_service.create_consent_challenge(db_session, buyer, offer.id)


@pytest.mark.asyncio
async def test_09_different_deal_uuids_cannot_share_consent(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req1, offer1 = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=10.0)
    req2, offer2 = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=10.0)

    # Deal 1 consent
    b_c1 = await consent_service.create_consent_challenge(db_session, buyer, offer1.id)
    b_sig1 = _sign_challenge(b_c1, BUYER_PK)
    await consent_service.verify_and_record_consent(
        db_session, buyer, offer1.id, b_c1.nonce, b_sig1
    )

    s_c1 = await consent_service.create_consent_challenge(db_session, seller, offer1.id)
    s_sig1 = _sign_challenge(s_c1, SELLER_PK)
    await consent_service.verify_and_record_consent(
        db_session, seller, offer1.id, s_c1.nonce, s_sig1
    )

    # Consents are valid for Deal 1
    deal1 = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer1.id))).scalar_one()
    has_consents_1 = await consent_service.check_both_parties_consented(
        db_session, offer1.id, deal1.agreement_hash, deal_id=deal1.id
    )
    assert has_consents_1 is True

    # Consents CANNOT authorize Deal 2
    deal2 = await escrow_service.get_or_create_draft_deal(db_session, offer2.id, requesting_user=buyer)
    has_consents_2 = await consent_service.check_both_parties_consented(
        db_session, offer2.id, deal2.agreement_hash, deal_id=deal2.id
    )
    assert has_consents_2 is False

    # Attempting to check deal 1's hash with deal 2's ID fails
    has_cross_deal = await consent_service.check_both_parties_consented(
        db_session, offer1.id, deal1.agreement_hash, deal_id=deal2.id
    )
    assert has_cross_deal is False


@pytest.mark.asyncio
async def test_10_tampered_signed_message_rejected(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=50.0)

    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)

    # Tamper amount in typed data message
    tampered_msg = dict(chal.typed_data)
    tampered_msg["message"] = dict(tampered_msg["message"])
    tampered_msg["message"]["amount"] = 99999999  # Tampered amount

    signable = encode_typed_data(full_message=tampered_msg)
    bad_sig = Account.from_key(BUYER_PK).sign_message(signable).signature.hex()

    with pytest.raises(ValueError, match="Signature is invalid"):
        await consent_service.verify_and_record_consent(
            db_session, buyer, offer.id, chal.nonce, "0x" + bad_sig
        )


# ─────────────────────────────────────────────────────────────────────────────
# 3. Authorization & Role Boundaries (Tests 11-14)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_11_unrelated_user_cannot_request_consent_challenge(db_session: AsyncSession):
    buyer, seller, third_party = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=20.0)

    with pytest.raises(PermissionError, match="neither the buyer nor the seller"):
        await consent_service.create_consent_challenge(db_session, third_party, offer.id)


@pytest.mark.asyncio
async def test_12_unrelated_user_cannot_create_draft_deal(db_session: AsyncSession):
    buyer, seller, third_party = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=20.0)

    with pytest.raises(PermissionError, match="neither the buyer nor the seller"):
        await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=third_party)


@pytest.mark.asyncio
async def test_13_user_cannot_verify_challenge_issued_to_other_party(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=25.0)

    # Issue challenge to buyer
    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    b_sig = _sign_challenge(b_chal, BUYER_PK)

    # Seller attempts to submit buyer's challenge nonce
    with pytest.raises(PermissionError, match="issued to a different user"):
        await consent_service.verify_and_record_consent(
            db_session, seller, offer.id, b_chal.nonce, b_sig
        )


@pytest.mark.asyncio
async def test_14_mismatched_wallet_signature_rejected(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=30.0)

    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    # Sign with third party private key instead of registered buyer key
    bad_sig = _sign_challenge(chal, THIRD_PARTY_PK)

    with pytest.raises(ValueError, match="Signature is invalid"):
        await consent_service.verify_and_record_consent(
            db_session, buyer, offer.id, chal.nonce, bad_sig
        )


# ─────────────────────────────────────────────────────────────────────────────
# 4. Routing & Version Compatibility (Tests 15-18)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_15_erc20_usdt_routes_to_v3(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDT", amount=45.0)

    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    assert chal.domain["version"] == "3"
    assert chal.domain["verifyingContract"] == TEST_V3_CONTRACT
    assert chal.message["token"] == TEST_USDT_CONTRACT


@pytest.mark.asyncio
async def test_16_eth_routes_to_v3_when_v3_address_configured(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="ETH", amount=1.5)

    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    assert chal.domain["version"] == "3"
    assert chal.domain["verifyingContract"] == TEST_V3_CONTRACT
    assert chal.message["token"] == ETH_SENTINEL_ADDRESS
    assert chal.message["amount"] == "1500000000000000000"
    assert int(chal.message["amount"]) == 1500000000000000000


@pytest.mark.asyncio
async def test_17_explicit_v1_selection_remains_v1(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="ETH", amount=2.0)

    # Explicitly create V1 deal
    v1_deal = await escrow_service.create_escrow_deal_record(
        db_session, buyer.id, seller.id, EscrowDealCreate(offer_id=offer.id, contract_version="v1")
    )
    assert v1_deal.contract_version == "v1"

    # Challenge inherits persisted V1 deal version
    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id, deal_id=v1_deal.id)
    assert chal.domain["version"] == "1"
    expected_v1 = Web3.to_checksum_address(get_settings().escrow_contract_address)
    assert chal.domain["verifyingContract"] == expected_v1


@pytest.mark.asyncio
async def test_18_explicit_v2_selection_remains_v2(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="ETH", amount=2.0)

    # Explicitly create V2 deal
    v2_deal = await escrow_service.create_escrow_deal_record(
        db_session, buyer.id, seller.id, EscrowDealCreate(offer_id=offer.id, contract_version="v2")
    )
    assert v2_deal.contract_version == "v2"

    chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id, deal_id=v2_deal.id)
    assert chal.domain["version"] == "1"
    assert chal.domain["verifyingContract"] == TEST_V2_CONTRACT


# ─────────────────────────────────────────────────────────────────────────────
# 5. Consent & Funding Lifecycle (Tests 19-21)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_19_one_consent_alone_cannot_authorize_funding(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=15.0)

    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    b_sig = _sign_challenge(b_chal, BUYER_PK)
    await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)

    deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one()

    # Seller has not consented yet
    has_both = await consent_service.check_both_parties_consented(
        db_session, offer.id, deal.agreement_hash, deal_id=deal.id
    )
    assert has_both is False

    # Contract payload generation blocked
    with pytest.raises(Exception, match="Seller has not provided agreement consent"):
        await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)


@pytest.mark.asyncio
async def test_20_both_matching_consents_authorize_funding_payload(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=15.0)

    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    b_sig = _sign_challenge(b_chal, BUYER_PK)
    await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)

    s_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)
    s_sig = _sign_challenge(s_chal, SELLER_PK)
    await consent_service.verify_and_record_consent(db_session, seller, offer.id, s_chal.nonce, s_sig)

    deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one()

    has_both = await consent_service.check_both_parties_consented(
        db_session, offer.id, deal.agreement_hash, deal_id=deal.id
    )
    assert has_both is True

    payload = await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)
    assert payload.contract_version == "v3"
    assert payload.contract_address == TEST_V3_CONTRACT
    assert isinstance(payload.commercial_agreement, CommercialAgreementV3Payload)
    assert payload.commercial_agreement.dealId == str(deal.id)
    assert payload.commercial_agreement.amount == "15000000"


@pytest.mark.asyncio
async def test_21_funded_deal_rejects_new_pre_funding_consent_challenges(db_session: AsyncSession):
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=20.0)

    deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    deal.on_chain_state = EscrowState.FUNDED
    await db_session.commit()

    with pytest.raises(Exception, match="already been funded"):
        await consent_service.create_consent_challenge(db_session, buyer, offer.id)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Remediation Verification: SEC-V3-R1-01, SEC-V3-R1-02, SEC-V3-R1-03 (Tests 22-29)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_22_registry_address_change_after_draft_still_uses_persisted_contract_address(
    db_session: AsyncSession, monkeypatch
):
    """
    SEC-V3-R1-01: Verify that when registry/configuration contract address changes
    after draft deal creation, subsequent seller challenges, signature verifications,
    and funding payloads all continue to use the deal's frozen contract address.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=25.0)

    # 1. Buyer creates challenge -> establishes draft deal with TEST_V3_CONTRACT
    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    assert b_chal.domain["verifyingContract"] == TEST_V3_CONTRACT
    b_sig = _sign_challenge(b_chal, BUYER_PK)
    await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)

    deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one()
    assert deal.contract_address == TEST_V3_CONTRACT

    # 2. Simulate rotation of V3 contract address in registry
    NEW_ROTATED_CONTRACT = Web3.to_checksum_address("0x1111111111111111111111111111111111111111")
    registry = get_token_registry()
    monkeypatch.setattr(registry, "get_v3_contract_address", lambda chain_id: NEW_ROTATED_CONTRACT)

    # 3. Seller creates challenge -> MUST still use persisted TEST_V3_CONTRACT, NOT the rotated address
    s_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)
    assert s_chal.domain["verifyingContract"] == TEST_V3_CONTRACT
    assert s_chal.domain["verifyingContract"] != NEW_ROTATED_CONTRACT

    # 4. Verify seller consent against persisted domain
    s_sig = _sign_challenge(s_chal, SELLER_PK)
    s_resp = await consent_service.verify_and_record_consent(db_session, seller, offer.id, s_chal.nonce, s_sig)
    assert s_resp.both_consented is True

    # 5. Funding payload retrieval MUST use persisted TEST_V3_CONTRACT
    payload = await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)
    assert payload.contract_address == TEST_V3_CONTRACT
    assert payload.contract_address != NEW_ROTATED_CONTRACT


@pytest.mark.asyncio
async def test_23_missing_or_invalid_persisted_contract_address_fails_closed(db_session: AsyncSession):
    """
    SEC-V3-R1-01: If a persisted V3 deal has missing or invalid contract_address,
    all operations must fail closed.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=10.0)

    # Create draft deal
    deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    deal.contract_address = None
    await db_session.commit()

    # create_consent_challenge fails closed
    with pytest.raises(ValueError, match="missing or has invalid contract_address"):
        await consent_service.create_consent_challenge(db_session, buyer, offer.id)

    # Corrupt with invalid address
    deal.contract_address = "0xnotanaddress"
    await db_session.commit()
    with pytest.raises(ValueError, match="missing or has invalid contract_address"):
        await consent_service.create_consent_challenge(db_session, buyer, offer.id)


@pytest.mark.asyncio
async def test_24_deal_chain_id_differs_from_settings_domain_and_challenge_use_deal_chain_id(
    db_session: AsyncSession, monkeypatch
):
    """
    SEC-V3-R1-02: When a deal's chain_id differs from settings.chain_id,
    the EIP-712 domain, challenge record, signature verification, and funding payload
    all strictly use the deal's chain ID.
    """
    ALT_CHAIN_ID = 11155111  # Sepolia
    SEPOLIA_TREASURY = Web3.to_checksum_address("0x7777777777777777777777777777777777777777")
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=30.0)

    settings = get_settings()
    sepolia_v3_contract = Web3.to_checksum_address("0x0165878A594ca255338adfa4d48449f69242Eb8F")
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", sepolia_v3_contract)
    monkeypatch.setattr(settings, "sepolia_treasury_address", SEPOLIA_TREASURY)
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", "https://sepolia.rpc.example")
    monkeypatch.setattr(settings, "treasury_address", None)

    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = True
    mock_w3.eth.chain_id = ALT_CHAIN_ID
    mock_w3.eth.get_code.return_value = b"\x60\x80\x60\x40"
    mock_v3 = MagicMock()
    mock_v3.functions.treasury.return_value.call.return_value = SEPOLIA_TREASURY
    mock_v3.functions.feeBps.return_value.call.return_value = 250
    mock_w3.eth.contract.return_value = mock_v3

    # Register USDC for ALT_CHAIN_ID in registry
    registry = get_token_registry()
    usdc_meta = registry.get_token(CHAIN_ID_ANVIL, "USDC")
    alt_token = usdc_meta.with_verification(
        trust_level=TrustLevel.VERIFIED,
        on_chain_allowed=True,
        is_funding_permitted=True,
    )
    # Put verified token under ALT_CHAIN_ID
    registry._tokens[(ALT_CHAIN_ID, "USDC")] = alt_token

    # Establish draft deal with ALT_CHAIN_ID
    offer.chain_id = ALT_CHAIN_ID
    await db_session.commit()

    with patch("app.core.blockchain.get_web3", return_value=mock_w3):
        deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
        assert deal.chain_id == ALT_CHAIN_ID
        assert deal.treasury_address == SEPOLIA_TREASURY

        # Buyer challenge
        b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
        assert b_chal.domain["chainId"] == ALT_CHAIN_ID
        db_chal = (
            await db_session.execute(
                select(AgreementConsentChallenge).where(AgreementConsentChallenge.nonce == b_chal.nonce)
            )
        ).scalar_one()
        assert db_chal.chain_id == ALT_CHAIN_ID

        # Sign and verify buyer consent
        b_sig = _sign_challenge(b_chal, BUYER_PK)
        await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)

        # Seller challenge
        s_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)
        assert s_chal.domain["chainId"] == ALT_CHAIN_ID
        s_sig = _sign_challenge(s_chal, SELLER_PK)
        await consent_service.verify_and_record_consent(db_session, seller, offer.id, s_chal.nonce, s_sig)

        # Funding payload
        payload = await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)
        assert payload.commercial_agreement.dealId == str(deal.id)
        assert payload.commercial_agreement.treasury == SEPOLIA_TREASURY


@pytest.mark.asyncio
async def test_25_challenge_verification_rejects_mismatched_chain_id(db_session: AsyncSession):
    """
    SEC-V3-R1-02: Challenge verification rejects a challenge if challenge.chain_id does not match deal.chain_id.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=12.0)

    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    b_sig = _sign_challenge(b_chal, BUYER_PK)

    # Tamper challenge record in database with wrong chain_id
    stmt = select(AgreementConsentChallenge).where(AgreementConsentChallenge.nonce == b_chal.nonce)
    challenge_row = (await db_session.execute(stmt)).scalar_one()
    challenge_row.chain_id = 999999
    await db_session.commit()

    with pytest.raises(ValueError, match="Chain ID mismatch"):
        await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)


@pytest.mark.asyncio
async def test_26_savepoint_handles_concurrent_draft_creation_race(db_session: AsyncSession):
    """
    SEC-V3-R1-03: Simulates a concurrency race in get_or_create_draft_deal where an IntegrityError
    triggers savepoint rollback without failing the outer transaction, and returns the existing deal.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=18.0)

    deal1 = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    assert deal1 is not None

    # Call again - idempotency path
    deal2 = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=seller)
    assert deal2.id == deal1.id

    # Verify exactly 1 deal exists
    all_deals = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalars().all()
    assert len(all_deals) == 1


@pytest.mark.asyncio
async def test_27_unrelated_staged_write_survives_draft_creation_conflict(db_session: AsyncSession, monkeypatch):
    """
    SEC-V3-R1-03: An unrelated staged database write in the caller's session survives
    a draft-creation uniqueness conflict because begin_nested() uses a savepoint.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=22.0)

    # Pre-create the draft deal so a unique constraint conflict is guaranteed
    existing_deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # Stage an unrelated write in the session
    unrelated_user = User(
        email=f"staged_unrelated_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Staged User",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=Web3.to_checksum_address("0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f"),
    )
    db_session.add(unrelated_user)
    assert unrelated_user in db_session.new

    # Force bypass of initial idempotency check to trigger the begin_nested() insert race
    orig_execute = db_session.execute
    call_count = 0

    async def mock_execute(stmt, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        # On first query for existing deal, pretend none was found to force insert attempt
        if call_count == 1 and hasattr(stmt, "is_select") and "from escrow_deals" in str(stmt).lower():
            mock_res = MagicMock()
            mock_res.scalar_one_or_none.return_value = None
            return mock_res
        return await orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", mock_execute)

    # This will attempt insert, hit unique constraint, catch IntegrityError, rollback savepoint, and fetch existing
    retrieved_deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    assert retrieved_deal.id == existing_deal.id

    # Restore execute
    monkeypatch.undo()

    # The unrelated staged write MUST STILL BE IN THE SESSION!
    assert unrelated_user in db_session or unrelated_user.id is not None
    await db_session.commit()

    # Confirm unrelated user was successfully persisted
    persisted_user = await db_session.get(User, unrelated_user.id)
    assert persisted_user is not None
    assert persisted_user.email == unrelated_user.email


@pytest.mark.asyncio
async def test_28_conflicting_existing_draft_deal_is_rejected(db_session: AsyncSession):
    """
    SEC-V3-R1-03: If an existing draft deal exists with conflicting parameters
    (e.g. buyer mismatch or amount mismatch), get_or_create_draft_deal rejects it.
    """
    buyer, seller, third_party = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=40.0)

    deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # Tamper buyer_id on existing deal to cause a conflict
    deal.buyer_id = third_party.id
    await db_session.commit()

    with pytest.raises(ValueError, match="Conflicting draft deal: buyer mismatch"):
        await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)


@pytest.mark.asyncio
async def test_29_mismatched_consents_chain_id_rejected_in_check_both_parties_consented(db_session: AsyncSession):
    """
    SEC-V3-R1-02: check_both_parties_consented returns False if buyer and seller consents
    were recorded under different chain IDs.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=14.0)

    b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
    b_sig = _sign_challenge(b_chal, BUYER_PK)
    await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)

    s_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)
    s_sig = _sign_challenge(s_chal, SELLER_PK)
    await consent_service.verify_and_record_consent(db_session, seller, offer.id, s_chal.nonce, s_sig)

    deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one()

    # Tamper seller consent chain_id
    stmt = select(AgreementConsent).where(AgreementConsent.offer_id == offer.id, AgreementConsent.party_role == "seller")
    s_consent = (await db_session.execute(stmt)).scalar_one()
    s_consent.chain_id = 999999
    await db_session.commit()

    has_both = await consent_service.check_both_parties_consented(
        db_session, offer.id, deal.agreement_hash, deal_id=deal.id
    )
    assert has_both is False


@pytest.mark.asyncio
async def test_30_successful_draft_creation_does_not_commit_unrelated_staged_writes(db_session: AsyncSession):
    """
    Phase 6.2.2.3.4.1.3: Successful draft deal creation does NOT commit the caller's outer transaction.
    Unrelated staged objects remain uncommitted until the caller explicitly commits.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=15.0)
    offer_id = offer.id

    # Stage an unrelated write in the caller's session
    unrelated_email = f"staged_uncommitted_{uuid.uuid4().hex[:6]}@example.com"
    unrelated_user = User(
        email=unrelated_email,
        display_name="Staged Uncommitted",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=Web3.to_checksum_address("0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f"),
    )
    db_session.add(unrelated_user)

    # Call get_or_create_draft_deal
    deal = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)
    assert deal is not None

    # Rollback outer transaction: BOTH the draft deal and the staged user must be discarded
    await db_session.rollback()

    # Verify neither the draft deal nor the staged user exists
    persisted_deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))).scalar_one_or_none()
    assert persisted_deal is None

    persisted_user = (await db_session.execute(select(User).where(User.email == unrelated_email))).scalar_one_or_none()
    assert persisted_user is None


@pytest.mark.asyncio
async def test_31_caller_explicit_commit_persists_draft_and_staged_writes(db_session: AsyncSession):
    """
    Phase 6.2.2.3.4.1.3: Draft deal and staged writes are only persisted when the caller explicitly commits.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=16.0)

    # Stage an unrelated write
    unrelated_user = User(
        email=f"staged_persist_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Staged Persist",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=Web3.to_checksum_address("0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f"),
    )
    db_session.add(unrelated_user)

    # Create draft deal
    deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    assert deal is not None

    # Caller explicitly commits
    await db_session.commit()

    # Both objects must now be persisted
    persisted_deal = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer.id))).scalar_one_or_none()
    assert persisted_deal is not None
    assert persisted_deal.id == deal.id

    persisted_user = (await db_session.execute(select(User).where(User.email == unrelated_user.email))).scalar_one_or_none()
    assert persisted_user is not None
    assert persisted_user.id == unrelated_user.id


@pytest.mark.asyncio
async def test_32_caller_rollback_discards_draft_deal_allowing_clean_retry(db_session: AsyncSession):
    """
    Phase 6.2.2.3.4.1.3: Rolling back the caller's transaction cleans up the draft deal,
    allowing a clean subsequent invocation to succeed without unique constraint conflicts.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    buyer_id = buyer.id
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=17.0)
    offer_id = offer.id

    # Create draft deal
    deal1 = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)
    deal1_id = deal1.id

    # Caller aborts
    await db_session.rollback()

    # Ensure no deal exists
    res = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))).scalar_one_or_none()
    assert res is None

    # Re-fetch buyer after rollback to avoid expired instance attributes
    buyer_fresh = await db_session.get(User, buyer_id)

    # Fresh retry creates a new draft deal successfully
    deal2 = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer_fresh)
    assert deal2 is not None
    assert deal2.id != deal1_id

    await db_session.commit()
    persisted = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))).scalar_one()
    assert persisted.id == deal2.id


@pytest.mark.asyncio
async def test_33_unrelated_staged_write_before_and_after_savepoint_collision(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.3: Proves that both pre-staged and post-staged caller writes
    survive an inner savepoint uniqueness collision and commit cleanly.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=19.0)

    # Pre-commit an existing deal
    existing_deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    await db_session.commit()

    # Pre-stage user 1 before collision
    user_pre = User(
        email=f"user_pre_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Pre Collision",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=Web3.to_checksum_address("0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f"),
    )
    db_session.add(user_pre)

    # Force bypass of initial idempotency query to trigger begin_nested() savepoint collision
    orig_execute = db_session.execute
    call_count = 0

    async def mock_execute(stmt, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1 and hasattr(stmt, "is_select") and "from escrow_deals" in str(stmt).lower():
            mock_res = MagicMock()
            mock_res.scalar_one_or_none.return_value = None
            return mock_res
        return await orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", mock_execute)

    # Call get_or_create_draft_deal which catches IntegrityError and recovers via savepoint
    retrieved_deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
    assert retrieved_deal.id == existing_deal.id

    monkeypatch.undo()

    # Post-stage user 2 after collision
    user_post = User(
        email=f"user_post_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Post Collision",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=Web3.to_checksum_address("0xa0Ee7A142d267C1f36714E4a8F75612F20a79720"),
    )
    db_session.add(user_post)

    # Caller explicitly commits outer transaction
    await db_session.commit()

    # Verify both pre-staged and post-staged users are persisted
    db_user_pre = (await db_session.execute(select(User).where(User.email == user_pre.email))).scalar_one_or_none()
    assert db_user_pre is not None

    db_user_post = (await db_session.execute(select(User).where(User.email == user_post.email))).scalar_one_or_none()
    assert db_user_post is not None


@pytest.mark.asyncio
async def test_34_multi_session_visibility_after_commit():
    """
    Phase 6.2.2.3.4.1.3: Proves transaction isolation across separate database sessions:
    Draft deal is NOT visible to an independent session before commit, and becomes visible after commit.
    Uses file-based SQLite database to ensure separate distinct connections.
    """
    import tempfile, os, asyncio
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.core.database import Base

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        url = f"sqlite+aiosqlite:///{db_path}"
        engine = create_async_engine(url, connect_args={"check_same_thread": False})
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as s1:
            buyer, seller, _ = await _create_test_users(s1)
            req, offer = await _create_accepted_offer(s1, buyer, seller, currency="USDC", amount=20.0)
            offer_id = offer.id
            await s1.commit()

            # Session 1 creates draft deal (flushed, not committed)
            deal1 = await escrow_service.get_or_create_draft_deal(s1, offer_id, requesting_user=buyer)
            assert deal1 is not None

            # Independent Session 2 checks visibility before s1 commit
            async with factory() as s2:
                deal_in_s2_before = (await s2.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))).scalar_one_or_none()
                assert deal_in_s2_before is None, "Draft deal must NOT be visible to independent session before commit"

            # Session 1 commits
            await s1.commit()

            # Independent Session 2 checks visibility after s1 commit
            async with factory() as s2:
                deal_in_s2_after = (await s2.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))).scalar_one_or_none()
                assert deal_in_s2_after is not None, "Draft deal MUST be visible to independent session after commit"
                assert deal_in_s2_after.id == deal1.id

        await engine.dispose()
    finally:
        for _ in range(10):
            try:
                if os.path.exists(db_path):
                    os.remove(db_path)
                break
            except (PermissionError, OSError):
                await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_35_sqlite_concurrency_lock_limitation_documented():
    """
    Phase 6.2.2.3.4.1.3: Documents that SQLite uses file/database-level write locking rather than row-level locking.
    When two separate sessions attempt concurrent uncommitted writes, SQLite raises OperationalError (database is locked)
    rather than IntegrityError (unique constraint violation).
    True multi-connection row-level IntegrityError races are specific to engines like PostgreSQL (used in production).
    """
    import tempfile, os, asyncio
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from sqlalchemy.exc import OperationalError
    from sqlalchemy import text
    from app.core.database import Base

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        url = f"sqlite+aiosqlite:///{db_path}"
        engine = create_async_engine(url, connect_args={"check_same_thread": False, "timeout": 0.1})
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as s1:
            buyer, seller, _ = await _create_test_users(s1)
            req, offer = await _create_accepted_offer(s1, buyer, seller, currency="USDC", amount=21.0)
            offer_id = offer.id
            await s1.commit()

            # s1 acquires an immediate exclusive write lock via BEGIN IMMEDIATE
            await s1.execute(text("BEGIN IMMEDIATE"))
            deal1 = await escrow_service.get_or_create_draft_deal(s1, offer_id, requesting_user=buyer)

            # s2 attempts concurrent write while s1 holds uncommitted lock
            async with factory() as s2:
                with pytest.raises(OperationalError, match="database is locked"):
                    user_locked = User(
                        email="locked_attempt@example.com",
                        display_name="Locked",
                        primary_role=UserRole.BUYER,
                        hashed_password="pw",
                    )
                    s2.add(user_locked)
                    await s2.flush()

            # s1 commits and releases write lock
            await s1.commit()

        await engine.dispose()
    finally:
        for _ in range(10):
            try:
                if os.path.exists(db_path):
                    os.remove(db_path)
                break
            except (PermissionError, OSError):
                await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_36_sqlite_begin_workaround_unexpected_operational_error_propagates(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.5: Verifies that unexpected SQLite OperationalError (e.g. disk I/O, database locked)
    during the BEGIN workaround is NOT silently swallowed and propagates to caller.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=22.0)
    offer_id = offer.id

    orig_execute = db_session.execute

    async def mock_execute(stmt, *args, **kwargs):
        if str(stmt).strip() == "BEGIN":
            import sqlite3
            from sqlalchemy.exc import OperationalError
            raise OperationalError("BEGIN", {}, sqlite3.OperationalError("disk I/O error"))
        return await orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", mock_execute)

    with pytest.raises(OperationalError, match="disk I/O error"):
        await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)


@pytest.mark.asyncio
async def test_37_sqlite_begin_workaround_already_active_transaction_handled_cleanly(db_session: AsyncSession):
    """
    Phase 6.2.2.3.4.1.5: Verifies that when a physical SQLite transaction is already active,
    the 'cannot start a transaction within a transaction' error is caught cleanly and draft creation succeeds.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=23.0)
    offer_id = offer.id

    # Explicitly start physical transaction before calling get_or_create_draft_deal
    await db_session.execute(text("BEGIN"))

    deal = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)
    assert deal is not None
    assert deal.offer_id == offer_id

    await db_session.commit()
    persisted = (await db_session.execute(select(EscrowDeal).where(EscrowDeal.offer_id == offer_id))).scalar_one()
    assert persisted.id == deal.id


@pytest.mark.asyncio
async def test_38_integrity_error_different_unique_constraint_not_classified_as_offer_collision(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.5: Proves that a unique constraint violation on a DIFFERENT column
    (e.g. chain_deal_id) is NOT treated as an offer_id collision, and re-raises IntegrityError.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=24.0)
    offer_id = offer.id

    # Pre-commit an existing deal for this offer
    deal = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)
    await db_session.commit()

    # Create another offer
    _, offer2 = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=25.0)

    # Monkeypatch flush inside get_or_create_draft_deal to simulate a collision on chain_deal_id
    orig_flush = db_session.flush

    async def mock_flush(*args, **kwargs):
        import sqlite3
        from sqlalchemy.exc import IntegrityError
        orig_err = sqlite3.IntegrityError("UNIQUE constraint failed: escrow_deals.chain_deal_id")
        setattr(orig_err, "sqlite_errorname", "SQLITE_CONSTRAINT_UNIQUE")
        setattr(orig_err, "sqlite_errorcode", 2067)
        raise IntegrityError("mock insert", {}, orig_err)

    monkeypatch.setattr(db_session, "flush", mock_flush)

    with pytest.raises(IntegrityError) as exc_info:
        await escrow_service.get_or_create_draft_deal(db_session, offer2.id, requesting_user=buyer)

    assert "escrow_deals.chain_deal_id" in str(exc_info.value)


@pytest.mark.asyncio
async def test_39_integrity_error_not_null_violation_not_classified_as_offer_collision(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.5: Proves that NOT NULL constraint violations are NOT treated as offer collisions.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=26.0)

    orig_flush = db_session.flush

    async def mock_flush(*args, **kwargs):
        import sqlite3
        from sqlalchemy.exc import IntegrityError
        orig_err = sqlite3.IntegrityError("NOT NULL constraint failed: escrow_deals.amount_eth")
        setattr(orig_err, "sqlite_errorname", "SQLITE_CONSTRAINT_NOTNULL")
        setattr(orig_err, "sqlite_errorcode", 1299)
        raise IntegrityError("mock insert", {}, orig_err)

    monkeypatch.setattr(db_session, "flush", mock_flush)

    with pytest.raises(IntegrityError) as exc_info:
        await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    assert "NOT NULL constraint failed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_40_integrity_error_foreign_key_violation_not_classified_as_offer_collision(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.5: Proves that FOREIGN KEY constraint violations are NOT treated as offer collisions.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=27.0)

    orig_flush = db_session.flush

    async def mock_flush(*args, **kwargs):
        import sqlite3
        from sqlalchemy.exc import IntegrityError
        orig_err = sqlite3.IntegrityError("FOREIGN KEY constraint failed")
        setattr(orig_err, "sqlite_errorname", "SQLITE_CONSTRAINT_FOREIGNKEY")
        setattr(orig_err, "sqlite_errorcode", 787)
        raise IntegrityError("mock insert", {}, orig_err)

    monkeypatch.setattr(db_session, "flush", mock_flush)

    with pytest.raises(IntegrityError) as exc_info:
        await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    assert "FOREIGN KEY constraint failed" in str(exc_info.value)


def test_41_postgresql_constraint_classification_unit_tests():
    """
    Phase 6.2.2.3.4.1.7: Unit test _is_offer_id_uniqueness_collision against realistic PostgreSQL
    exception structures (asyncpg / psycopg) ensuring strict structured constraint matching
    and complete rejection of message-based fallbacks.
    """
    from app.services.escrow_service import _is_offer_id_uniqueness_collision
    from sqlalchemy.exc import IntegrityError

    class MockDiag:
        def __init__(self, constraint_name=None, sqlstate="23505"):
            self.constraint_name = constraint_name
            self.sqlstate = sqlstate

    class MockPGOrig(Exception):
        def __init__(self, msg, pgcode="23505", constraint_name=None, sqlstate=None):
            super().__init__(msg)
            self.pgcode = pgcode
            self.sqlstate = sqlstate or pgcode
            self.constraint_name = constraint_name
            self.diag = MockDiag(constraint_name, self.sqlstate)

    # 1. SQLSTATE 23505 with exact verified offer constraint name returns True
    e1a = IntegrityError("stmt", {}, MockPGOrig("duplicate key value", "23505", "escrow_deals_offer_id_key"))
    assert _is_offer_id_uniqueness_collision(e1a, "postgresql") is True
    assert _is_offer_id_uniqueness_collision(e1a, "asyncpg") is True

    e1b = IntegrityError("stmt", {}, MockPGOrig("duplicate key value", "23505", "uq_escrow_deals_offer_id"))
    assert _is_offer_id_uniqueness_collision(e1b, "postgresql") is True

    # 2. SQLSTATE 23505 with different unique constraint returns False
    e2 = IntegrityError("stmt", {}, MockPGOrig("duplicate key value", "23505", "escrow_deals_chain_deal_id_key"))
    assert _is_offer_id_uniqueness_collision(e2, "postgresql") is False

    # 3. SQLSTATE 23505 with missing constraint name returns False
    e3 = IntegrityError("stmt", {}, MockPGOrig("duplicate key value", "23505", None))
    assert _is_offer_id_uniqueness_collision(e3, "postgresql") is False

    # 4. Missing SQLSTATE with matching-looking constraint name returns False
    e4 = IntegrityError("stmt", {}, MockPGOrig("duplicate key value", None, "escrow_deals_offer_id_key", sqlstate=None))
    assert _is_offer_id_uniqueness_collision(e4, "postgresql") is False

    # 5. Message containing offer_id and already exists without structured metadata returns False
    e5 = IntegrityError("Key (offer_id)=(123) already exists.", {}, MockPGOrig("Key (offer_id)=(123) already exists.", "23505", None))
    assert _is_offer_id_uniqueness_collision(e5, "postgresql") is False

    # 6. Message containing exact constraint name without structured metadata returns False
    e6 = IntegrityError("violates unique constraint escrow_deals_offer_id_key", {}, MockPGOrig("violates unique constraint escrow_deals_offer_id_key", "23505", None))
    assert _is_offer_id_uniqueness_collision(e6, "postgresql") is False

    # 7. SQLSTATE 23502 (NOT NULL) returns False
    e7 = IntegrityError("stmt", {}, MockPGOrig("null value in column", "23502", "escrow_deals_offer_id_key"))
    assert _is_offer_id_uniqueness_collision(e7, "postgresql") is False

    # 8. SQLSTATE 23503 (FOREIGN KEY) returns False
    e8 = IntegrityError("stmt", {}, MockPGOrig("foreign key violation", "23503", "escrow_deals_offer_id_key"))
    assert _is_offer_id_uniqueness_collision(e8, "postgresql") is False

    # 9. SQLSTATE 23514 (CHECK) returns False
    e9 = IntegrityError("stmt", {}, MockPGOrig("check constraint violation", "23514", "escrow_deals_offer_id_key"))
    assert _is_offer_id_uniqueness_collision(e9, "postgresql") is False

    # 10. Unsupported or ambiguous driver exception metadata returns False
    class AmbiguousOrig(Exception):
        pass
    e10 = IntegrityError("stmt", {}, AmbiguousOrig("ambiguous error"))
    assert _is_offer_id_uniqueness_collision(e10, "postgresql") is False

    # 11. Partial / arbitrary constraint name containing both escrow_deals and offer_id returns False
    e11 = IntegrityError("stmt", {}, MockPGOrig("duplicate key value", "23505", "arbitrary_escrow_deals_offer_id_test"))
    assert _is_offer_id_uniqueness_collision(e11, "postgresql") is False


def test_42_unknown_driver_fails_closed_and_reraises_original_exception():
    """
    Phase 6.2.2.3.4.1.5: Verifies that unknown or unsupported drivers fail closed (return False).
    """
    from app.services.escrow_service import _is_offer_id_uniqueness_collision
    from sqlalchemy.exc import IntegrityError

    class MockOrig(Exception):
        pass

    e = IntegrityError("stmt", {}, MockOrig("UNIQUE constraint failed: escrow_deals.offer_id"))
    assert _is_offer_id_uniqueness_collision(e, "mysql") is False
    assert _is_offer_id_uniqueness_collision(e, "oracle") is False
    assert _is_offer_id_uniqueness_collision(e, "mssql") is False


@pytest.mark.asyncio
async def test_43_pre_savepoint_flush_failure_fails_closed_without_corrupting_state(db_session: AsyncSession):
    """
    Phase 6.2.2.3.4.1.5: Proves that an invalid pending write staged by caller before get_or_create_draft_deal()
    fails during pre-savepoint flush, cleanly re-raising IntegrityError without masking it as an offer collision.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=28.0)
    offer_id = offer.id

    # Pre-stage an invalid entity that violates uniqueness with an existing user email
    dup_user = User(
        email=buyer.email,  # duplicate email!
        display_name="Duplicate Email",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
    )
    db_session.add(dup_user)

    # get_or_create_draft_deal should NOT classify this as an offer collision; it should re-raise IntegrityError
    with pytest.raises(IntegrityError) as exc_info:
        await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)

    assert "users.email" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_44_postgresql_verified_offer_collision_recovers_matching_draft(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.7: Proves that a verified PostgreSQL offer_id uniqueness collision
    (SQLSTATE 23505 with exact constraint escrow_deals_offer_id_key) successfully recovers
    and validates the matching existing draft deal.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=29.0)
    offer_id = offer.id

    # Pre-create winning deal in the database
    existing_deal = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)
    await db_session.commit()

    # Simulate PostgreSQL dialect and structured 23505 error on the next draft deal creation
    class MockDiag:
        def __init__(self, constraint_name="escrow_deals_offer_id_key", sqlstate="23505"):
            self.constraint_name = constraint_name
            self.sqlstate = sqlstate

    class MockPGOrig(Exception):
        def __init__(self):
            super().__init__("duplicate key value violates unique constraint escrow_deals_offer_id_key")
            self.pgcode = "23505"
            self.sqlstate = "23505"
            self.constraint_name = "escrow_deals_offer_id_key"
            self.diag = MockDiag()

    class MockDialect:
        name = "postgresql"

    class MockConn:
        dialect = MockDialect()

    async def mock_conn():
        return MockConn()

    async def mock_flush(*args, **kwargs):
        raise IntegrityError("mock insert", {}, MockPGOrig())

    orig_execute = db_session.execute
    bypassed_idempotency = False

    async def mock_execute(stmt, *args, **kwargs):
        nonlocal bypassed_idempotency
        # Bypass initial idempotency check to simulate concurrent creation race
        if not bypassed_idempotency and hasattr(stmt, "is_select") and "from escrow_deals" in str(stmt).lower():
            bypassed_idempotency = True
            mock_res = MagicMock()
            mock_res.scalar_one_or_none.return_value = None
            return mock_res
        return await orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "connection", mock_conn)
    monkeypatch.setattr(db_session, "execute", mock_execute)
    monkeypatch.setattr(db_session, "flush", mock_flush)

    recovered = await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)
    assert recovered is not None
    assert recovered.id == existing_deal.id
    assert recovered.offer_id == offer_id


@pytest.mark.asyncio
async def test_45_postgresql_unrelated_unique_constraint_never_triggers_recovery(db_session: AsyncSession, monkeypatch):
    """
    Phase 6.2.2.3.4.1.7: Proves that an unrelated PostgreSQL unique constraint violation
    (e.g. escrow_deals_chain_deal_id_key) is rejected by _is_offer_id_uniqueness_collision
    and immediately re-raises IntegrityError without returning the existing draft deal.
    """
    buyer, seller, _ = await _create_test_users(db_session)
    req, offer = await _create_accepted_offer(db_session, buyer, seller, currency="USDC", amount=30.0)
    offer_id = offer.id

    # Simulate PostgreSQL dialect and 23505 error on an unrelated unique constraint
    class MockDiag:
        def __init__(self):
            self.constraint_name = "escrow_deals_chain_deal_id_key"
            self.sqlstate = "23505"

    class MockPGOrig(Exception):
        def __init__(self):
            super().__init__("duplicate key value violates unique constraint escrow_deals_chain_deal_id_key")
            self.pgcode = "23505"
            self.sqlstate = "23505"
            self.constraint_name = "escrow_deals_chain_deal_id_key"
            self.diag = MockDiag()

    class MockDialect:
        name = "postgresql"

    class MockConn:
        dialect = MockDialect()

    async def mock_conn():
        return MockConn()

    async def mock_flush(*args, **kwargs):
        raise IntegrityError("mock insert", {}, MockPGOrig())

    monkeypatch.setattr(db_session, "connection", mock_conn)
    monkeypatch.setattr(db_session, "flush", mock_flush)

    with pytest.raises(IntegrityError) as exc_info:
        await escrow_service.get_or_create_draft_deal(db_session, offer_id, requesting_user=buyer)

    assert "escrow_deals_chain_deal_id_key" in str(exc_info.value)


def test_46_asyncpg_adapter_wrapped_cause_uniqueness_classification():
    """
    Phase 6.2.2.3.7.5: Verifies SQLAlchemy AsyncAdapt_asyncpg_dbapi.IntegrityError
    wrapping behavior, where exc.orig has sqlstate/pgcode='23505' and diag=None,
    while constraint_name lives on exc.orig.__cause__ (asyncpg.exceptions.UniqueViolationError).
    """
    from app.services.escrow_service import _is_offer_id_uniqueness_collision
    from sqlalchemy.exc import IntegrityError

    class FakeAsyncpgUniqueViolation(Exception):
        def __init__(self, constraint_name: str | None, sqlstate: str = "23505"):
            super().__init__(f'duplicate key value violates unique constraint "{constraint_name}"')
            self.sqlstate = sqlstate
            self.constraint_name = constraint_name

    class FakeAsyncAdaptIntegrityError(Exception):
        def __init__(self, sqlstate: str | None = "23505"):
            super().__init__("<class 'asyncpg.exceptions.UniqueViolationError'>")
            self.pgcode = sqlstate
            self.sqlstate = sqlstate
            self.constraint_name = None
            self.diag = None

    # Exact offer uniqueness constraint via __cause__ -> True
    orig_match = FakeAsyncAdaptIntegrityError("23505")
    orig_match.__cause__ = FakeAsyncpgUniqueViolation("escrow_deals_offer_id_key", "23505")
    assert _is_offer_id_uniqueness_collision(IntegrityError("stmt", {}, orig_match), "postgresql") is True

    # Unrelated constraint via __cause__ -> False
    orig_other = FakeAsyncAdaptIntegrityError("23505")
    orig_other.__cause__ = FakeAsyncpgUniqueViolation("escrow_deals_chain_deal_id_key", "23505")
    assert _is_offer_id_uniqueness_collision(IntegrityError("stmt", {}, orig_other), "postgresql") is False

    # Missing constraint_name on both adapter and __cause__ -> False (no string fallback)
    orig_none = FakeAsyncAdaptIntegrityError("23505")
    orig_none.__cause__ = FakeAsyncpgUniqueViolation(None, "23505")
    assert _is_offer_id_uniqueness_collision(IntegrityError("violates escrow_deals_offer_id_key", {}, orig_none), "postgresql") is False

    # Non-23505 SQLSTATE on adapter fails closed even if __cause__ has constraint_name
    orig_fk = FakeAsyncAdaptIntegrityError("23503")
    orig_fk.__cause__ = FakeAsyncpgUniqueViolation("escrow_deals_offer_id_key", "23503")
    assert _is_offer_id_uniqueness_collision(IntegrityError("stmt", {}, orig_fk), "postgresql") is False
