"""
Phase 6.2.2.3.10.4 Regression & Security Tests for AUDIT-01 and AUDIT-02:
- Eliminates Anvil treasury fallback on Sepolia and enforces on-chain V3.treasury() / V3.feeBps() parity.
- Enforces strict fail-closed Sepolia V3 contract resolution across escrow_service paths.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import Web3

from app.config import Settings, get_settings
from app.core import blockchain
from app.core.blockchain import (
    ANVIL_DEFAULT_TREASURY_ADDRESS,
    ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
    ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
    check_blockchain_health,
    clear_v3_parity_cache,
    load_v3_contract_abi,
    normalize_rpc_endpoint_identity,
    resolve_rpc_url_for_chain,
    resolve_v1_contract_address,
    resolve_v2_contract_address,
    resolve_v3_platform_fee_bps,
    resolve_v3_treasury_address,
    sanitize_rpc_url,
    scrub_rpc_secrets,
    verify_v3_onchain_treasury_and_fee_parity,
)
from app.core.security import create_access_token
from app.core.token_registry import (
    CHAIN_ID_ANVIL,
    CHAIN_ID_SEPOLIA,
    ETH_SENTINEL_ADDRESS,
    TokenConfigurationError,
    TrustLevel,
    UnsupportedChainError,
    VerificationError,
    get_token_registry,
)
from app.models.models import (
    EscrowDeal,
    EscrowState,
    Offer,
    OfferStatus,
    Requirement,
    User,
    UserRole,
)
from app.schemas.escrow import EscrowDealCreate
from app.services import agreement_service, consent_service, escrow_service

BUYER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
BUYER_WALLET = Web3.to_checksum_address("0x70997970C51812dc3A010C7d01b50e0d17dc79C8")
SELLER_PK = "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"
SELLER_WALLET = Web3.to_checksum_address("0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC")

SEPOLIA_V3_ADDR = Web3.to_checksum_address("0x0165878A594ca255338adfa4d48449f69242Eb8F")
ANVIL_V3_ADDR = Web3.to_checksum_address("0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0")
V1_ADDR = Web3.to_checksum_address("0x5FbDB2315678afecb367f032d93F642f64180aa3")
V2_ADDR = Web3.to_checksum_address("0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512")
SEPOLIA_TREASURY = Web3.to_checksum_address("0x7777777777777777777777777777777777777777")
ALT_TREASURY = Web3.to_checksum_address("0x8888888888888888888888888888888888888888")
SEPOLIA_USDC = Web3.to_checksum_address("0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238")


def _make_mock_w3(
    *,
    chain_id: int = CHAIN_ID_SEPOLIA,
    treasury: str = SEPOLIA_TREASURY,
    fee_bps: int = 250,
    connected: bool = True,
    code: bytes = b"\x60\x80\x60\x40",
    read_error: Exception | None = None,
) -> MagicMock:
    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = connected
    mock_w3.eth.chain_id = chain_id
    mock_w3.eth.get_code.return_value = code
    mock_contract = MagicMock()
    if read_error is not None:
        mock_contract.functions.treasury.return_value.call.side_effect = read_error
        mock_contract.functions.feeBps.return_value.call.side_effect = read_error
    else:
        mock_contract.functions.treasury.return_value.call.return_value = treasury
        mock_contract.functions.feeBps.return_value.call.return_value = fee_bps
    mock_w3.eth.contract.return_value = mock_contract
    return mock_w3


def _sign_challenge(challenge, private_key: str) -> str:
    signable = encode_typed_data(
        domain_data=challenge.domain,
        message_types={"AgreementConsent": challenge.types["AgreementConsent"]},
        message_data=challenge.message,
    )
    return Account.sign_message(signable, private_key=private_key).signature.hex()


async def _seed_sepolia_offer(db: AsyncSession) -> tuple[User, User, Offer]:
    buyer = User(
        email=f"sep_buyer_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Sepolia Buyer",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=BUYER_WALLET,
    )
    seller = User(
        email=f"sep_seller_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Sepolia Seller",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=SELLER_WALLET,
    )
    db.add_all([buyer, seller])
    await db.commit()
    await db.refresh(buyer)
    await db.refresh(seller)

    req = Requirement(
        buyer_id=buyer.id,
        title="Sepolia Hardening Test",
        description="Test requirement",
        category="security",
        currency="USDC",
        token_address=SEPOLIA_USDC,
        token_decimals=6,
    )
    db.add(req)
    await db.commit()
    await db.refresh(req)

    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=25.0,
        currency="USDC",
        token_address=SEPOLIA_USDC,
        token_decimals=6,
        price_base_units="25000000",
        delivery_deadline=int(time.time()) + 86400,
        terms="Exact Sepolia terms",
        status=OfferStatus.ACCEPTED,
        chain_id=CHAIN_ID_SEPOLIA,
    )
    db.add(offer)
    await db.commit()
    await db.refresh(offer)
    return buyer, seller, offer


def _configure_sepolia_settings(
    monkeypatch,
    *,
    sepolia_v3: str | None = SEPOLIA_V3_ADDR,
    sepolia_treasury: str | None = SEPOLIA_TREASURY,
    generic_treasury: str | None = None,
    generic_v3: str | None = ANVIL_V3_ADDR,
    sepolia_rpc_url: str | None = "https://sepolia.rpc.example",
    fee_bps: int = 250,
    verify_usdc: bool = True,
) -> Settings:
    settings = get_settings()
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", sepolia_rpc_url)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", sepolia_v3)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", generic_v3)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", ANVIL_V3_ADDR)
    monkeypatch.setattr(settings, "sepolia_treasury_address", sepolia_treasury)
    monkeypatch.setattr(settings, "treasury_address", generic_treasury)
    monkeypatch.setattr(settings, "sepolia_usdc_contract_address", SEPOLIA_USDC)
    monkeypatch.setattr(settings, "platform_fee_bps", fee_bps)
    monkeypatch.setattr(settings, "token_verification_ttl_seconds", 300)

    registry = get_token_registry()
    registry.refresh_registry()
    if verify_usdc:
        meta = registry.get_token(CHAIN_ID_SEPOLIA, "USDC")
        registry._tokens[(CHAIN_ID_SEPOLIA, "USDC")] = meta.with_verification(
            trust_level=TrustLevel.VERIFIED,
            on_chain_allowed=True,
            is_funding_permitted=True,
        )
    return settings


# ═════════════════════════════════════════════════════════════════════════════
# AUDIT-01: Treasury Resolution, Anvil Isolation & On-Chain Parity
# ═════════════════════════════════════════════════════════════════════════════

def test_audit01_treasury_resolution_sepolia_fail_closed_and_anvil_compat():
    # Both Sepolia and generic treasury unset fails closed (never falls back to Anvil default)
    s_missing = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        treasury_address=None,
        sepolia_treasury_address=None,
    )
    with pytest.raises(ValueError, match="not configured"):
        resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_missing)

    # Explicitly blank / whitespace Sepolia treasury with unset generic fails closed
    for empty_val in ("", "   "):
        s_empty = Settings(
            chain_id=CHAIN_ID_SEPOLIA,
            treasury_address=None,
            sepolia_treasury_address=empty_val,
        )
        with pytest.raises(ValueError, match="not configured"):
            resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_empty)

    # Explicitly blank Sepolia treasury + valid explicit non-Anvil generic TREASURY_ADDRESS uses generic fallback
    s_blank_with_generic = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        treasury_address=SEPOLIA_TREASURY,
        sepolia_treasury_address="",
    )
    assert resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_blank_with_generic) == SEPOLIA_TREASURY

    # Generic treasury only (non-Anvil) works cleanly
    s_generic_only = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        treasury_address=SEPOLIA_TREASURY,
        sepolia_treasury_address=None,
    )
    assert resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_generic_only) == SEPOLIA_TREASURY

    # Matching Sepolia and generic treasuries succeed cleanly
    s_matching = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        treasury_address=SEPOLIA_TREASURY.upper(),
        sepolia_treasury_address=SEPOLIA_TREASURY.lower(),
    )
    assert resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_matching) == SEPOLIA_TREASURY

    # Conflicting non-blank Sepolia and generic treasuries are REJECTED explicitly
    s_conflict = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        treasury_address=ALT_TREASURY,
        sepolia_treasury_address=SEPOLIA_TREASURY,
    )
    with pytest.raises(ValueError, match="Conflicting Sepolia treasury configuration"):
        resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_conflict)

    # Malformed treasury fails closed
    s_bad = Settings(chain_id=CHAIN_ID_SEPOLIA, sepolia_treasury_address="not-an-address")
    with pytest.raises(ValueError, match="Invalid Sepolia treasury address"):
        resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_bad)

    # Zero treasury fails closed
    s_zero = Settings(chain_id=CHAIN_ID_SEPOLIA, sepolia_treasury_address=ETH_SENTINEL_ADDRESS)
    with pytest.raises(ValueError, match="zero address"):
        resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_zero)

    # Anvil default account #4 rejected on Sepolia in either field
    for kwargs in (
        {"treasury_address": ANVIL_DEFAULT_TREASURY_ADDRESS},
        {"sepolia_treasury_address": ANVIL_DEFAULT_TREASURY_ADDRESS},
    ):
        s_anvil_on_sepolia = Settings(chain_id=CHAIN_ID_SEPOLIA, **kwargs)
        with pytest.raises(ValueError, match="local Anvil default"):
            resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_anvil_on_sepolia)

    # Anvil-only treasury setting is ignored on Sepolia -> fails closed
    s_anvil_only_on_sepolia = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        anvil_treasury_address=SEPOLIA_TREASURY,
        treasury_address=None,
        sepolia_treasury_address=None,
    )
    with pytest.raises(ValueError, match="not configured"):
        resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_anvil_only_on_sepolia)

    # Valid Sepolia treasury only resolves cleanly
    s_valid = Settings(chain_id=CHAIN_ID_SEPOLIA, sepolia_treasury_address=SEPOLIA_TREASURY.lower())
    assert resolve_v3_treasury_address(CHAIN_ID_SEPOLIA, s_valid) == SEPOLIA_TREASURY

    # Local Anvil uses scoped anvil_treasury_address when treasury_address is unset
    s_anvil = Settings(chain_id=CHAIN_ID_ANVIL, treasury_address=None)
    assert resolve_v3_treasury_address(CHAIN_ID_ANVIL, s_anvil) == ANVIL_DEFAULT_TREASURY_ADDRESS

    # Excessive platform fee fails closed
    with pytest.raises(ValueError, match="platform_fee_bps"):
        resolve_v3_platform_fee_bps(Settings(platform_fee_bps=501))


def test_audit01_onchain_parity_errors_and_caching(monkeypatch):
    clear_v3_parity_cache()

    # Mismatched V3.treasury() fails closed
    w3_bad_treasury = _make_mock_w3(treasury=ALT_TREASURY, fee_bps=250)
    with pytest.raises(ValueError, match="Treasury configuration mismatch"):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            w3=w3_bad_treasury,
        )

    # Mismatched V3.feeBps() fails closed
    w3_bad_fee = _make_mock_w3(treasury=SEPOLIA_TREASURY, fee_bps=300)
    with pytest.raises(ValueError, match="Platform fee configuration mismatch"):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            w3=w3_bad_fee,
        )

    # Contract read failure fails closed
    w3_read_err = _make_mock_w3(read_error=RuntimeError("RPC timeout"))
    with pytest.raises(ValueError, match="Failed to read on-chain treasury"):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            w3=w3_read_err,
        )

    # Disconnected RPC fails closed
    w3_down = _make_mock_w3(connected=False)
    with pytest.raises(ValueError, match="not connected"):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            w3=w3_down,
        )

    # Missing deployed bytecode fails closed
    w3_no_code = _make_mock_w3(code=b"")
    with pytest.raises(ValueError, match="no deployed bytecode"):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            w3=w3_no_code,
        )

    # Matching treasury + feeBps caches across repeated calls via get_web3
    settings = get_settings()
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", "https://sepolia.rpc.example")
    w3_ok = _make_mock_w3(treasury=SEPOLIA_TREASURY, fee_bps=250)
    with patch("app.core.blockchain.get_web3", return_value=w3_ok):
        t1, f1 = verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=300,
        )
        t2, f2 = verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=300,
        )
    assert (t1, f1) == (SEPOLIA_TREASURY, 250)
    assert (t2, f2) == (SEPOLIA_TREASURY, 250)
    # Cached hit reused without invoking contract read twice
    assert w3_ok.eth.contract.return_value.functions.treasury.return_value.call.call_count == 1


@pytest.mark.asyncio
async def test_audit01_sepolia_agreement_creation_and_consent_parity(db_session: AsyncSession, monkeypatch):
    buyer, seller, offer = await _seed_sepolia_offer(db_session)

    # 1. Missing treasury on Sepolia blocks deal creation
    _configure_sepolia_settings(monkeypatch, sepolia_treasury=None, generic_treasury=None)
    with pytest.raises(ValueError, match="not configured"):
        await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # 2. Mismatched on-chain V3.treasury() blocks deal creation
    _configure_sepolia_settings(monkeypatch, sepolia_treasury=SEPOLIA_TREASURY)
    with patch("app.core.blockchain.get_web3", return_value=_make_mock_w3(treasury=ALT_TREASURY, fee_bps=250)):
        with pytest.raises(ValueError, match="Treasury configuration mismatch"):
            await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # 3. Mismatched on-chain V3.feeBps() blocks create_escrow_deal_record
    clear_v3_parity_cache()
    with patch("app.core.blockchain.get_web3", return_value=_make_mock_w3(treasury=SEPOLIA_TREASURY, fee_bps=400)):
        with pytest.raises(ValueError, match="Platform fee configuration mismatch"):
            await escrow_service.create_escrow_deal_record(
                db_session,
                buyer_id=buyer.id,
                seller_id=seller.id,
                data=EscrowDealCreate(offer_id=offer.id),
                offer=offer,
                requirement=offer.requirement,
            )

    # 4. Contract read failure blocks deal creation
    clear_v3_parity_cache()
    with patch(
        "app.core.blockchain.get_web3",
        return_value=_make_mock_w3(read_error=RuntimeError("node down")),
    ):
        with pytest.raises(ValueError, match="Failed to read on-chain treasury"):
            await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # 5. Matching Sepolia treasury & fee succeeds cleanly end-to-end across escrow + consent
    # Sepolia parity defaults to fresh live verification (ttl=0) so mid-flight on-chain mutations fail immediately.
    clear_v3_parity_cache()
    w3_ok = _make_mock_w3(treasury=SEPOLIA_TREASURY, fee_bps=250)
    with patch("app.core.blockchain.get_web3", return_value=w3_ok):
        deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
        assert deal.treasury_address == SEPOLIA_TREASURY
        assert deal.fee_bps == 250
        assert deal.contract_address == SEPOLIA_V3_ADDR

        b_chal = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
        assert b_chal.message["treasury"] == SEPOLIA_TREASURY
        assert b_chal.message["feeBps"] == 250
        b_sig = _sign_challenge(b_chal, BUYER_PK)
        await consent_service.verify_and_record_consent(db_session, buyer, offer.id, b_chal.nonce, b_sig)

        s_chal = await consent_service.create_consent_challenge(db_session, seller, offer.id)
        s_sig = _sign_challenge(s_chal, SELLER_PK)
        await consent_service.verify_and_record_consent(db_session, seller, offer.id, s_chal.nonce, s_sig)

        payload = await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)
        assert payload.contract_address == SEPOLIA_V3_ADDR
        assert payload.commercial_agreement.treasury == SEPOLIA_TREASURY
        assert payload.commercial_agreement.feeBps == 250

    # Every deal/consent/payload check performed a fresh live on-chain parity verification on Sepolia (0s stale window)
    assert w3_ok.eth.contract.return_value.functions.treasury.return_value.call.call_count == 6

    # On-chain V3.treasury() or V3.feeBps() mutation after deal creation is caught immediately
    with patch("app.core.blockchain.get_web3", return_value=_make_mock_w3(treasury=ALT_TREASURY, fee_bps=250)):
        with pytest.raises(ValueError, match="Treasury configuration mismatch"):
            await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)

    with patch("app.core.blockchain.get_web3", return_value=_make_mock_w3(treasury=SEPOLIA_TREASURY, fee_bps=300)):
        with pytest.raises(ValueError, match="Platform fee configuration mismatch"):
            await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)


# ═════════════════════════════════════════════════════════════════════════════
# AUDIT-02: Strict Sepolia V3 Contract Resolution in escrow_service.py
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_audit02_sepolia_contract_info_strict_and_anvil_v1_v2_preserved(monkeypatch):
    # Configured Sepolia address resolves strictly
    _configure_sepolia_settings(monkeypatch, sepolia_v3=SEPOLIA_V3_ADDR, generic_v3=ANVIL_V3_ADDR)
    info = escrow_service.get_contract_info()
    assert info["v3_address"] == SEPOLIA_V3_ADDR
    assert info["chain_id"] == CHAIN_ID_SEPOLIA

    # Missing Sepolia V3 address fails closed even when generic/Anvil V3 addresses are set
    for bad_val in (None, "", "   "):
        _configure_sepolia_settings(monkeypatch, sepolia_v3=bad_val, generic_v3=ANVIL_V3_ADDR)
        with pytest.raises(TokenConfigurationError):
            escrow_service.get_contract_info()

    # Registry raising arbitrary exception does NOT fall back to generic V3 address
    _configure_sepolia_settings(monkeypatch, sepolia_v3=SEPOLIA_V3_ADDR, generic_v3=ANVIL_V3_ADDR)
    with patch("app.services.escrow_service.get_token_registry", side_effect=RuntimeError("registry broken")):
        with pytest.raises(RuntimeError, match="registry broken"):
            escrow_service.get_contract_info()

    # Anvil resolution remains functional; V1/V2 without V3 still succeeds cleanly on Anvil
    settings = get_settings()
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    monkeypatch.setattr(settings, "escrow_contract_address", V1_ADDR)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", V2_ADDR)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", None)
    get_token_registry().refresh_registry()

    anvil_info = escrow_service.get_contract_info()
    assert anvil_info["address"] == V1_ADDR
    assert anvil_info["v2_address"] == V2_ADDR
    assert anvil_info["v3_address"] is None

    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", ANVIL_V3_ADDR)
    get_token_registry().refresh_registry()
    anvil_v3_info = escrow_service.get_contract_info()
    assert anvil_v3_info["v3_address"] == ANVIL_V3_ADDR


@pytest.mark.asyncio
async def test_audit02_verify_funding_and_sync_state_never_fallback_on_sepolia(
    db_session: AsyncSession, monkeypatch
):
    buyer, seller, offer = await _seed_sepolia_offer(db_session)
    _configure_sepolia_settings(
        monkeypatch, sepolia_v3=SEPOLIA_V3_ADDR, sepolia_treasury=SEPOLIA_TREASURY, generic_v3=ANVIL_V3_ADDR
    )

    with patch("app.core.blockchain.get_web3", return_value=_make_mock_w3(treasury=SEPOLIA_TREASURY, fee_bps=250)):
        deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)

    # Set chain_deal_id on separate state or test verify_funding_transaction while deal.on_chain_state is None
    tx_hash = "0x" + "11" * 32
    mock_rpc = MagicMock()
    mock_rpc.is_connected.return_value = True
    mock_rpc.eth.chain_id = CHAIN_ID_SEPOLIA
    mock_rpc.eth.get_transaction.return_value = {
        "blockNumber": 100,
        "chainId": CHAIN_ID_SEPOLIA,
        "to": SEPOLIA_V3_ADDR,
        "from": BUYER_WALLET,
    }
    mock_rpc.eth.get_transaction_receipt.return_value = {
        "blockNumber": 100,
        "status": 1,
        "to": SEPOLIA_V3_ADDR,
        "logs": [],
    }

    # 1. Missing or empty Sepolia V3 address fails closed in verify_funding_transaction
    for bad_val in (None, "", "   "):
        _configure_sepolia_settings(
            monkeypatch, sepolia_v3=bad_val, sepolia_treasury=SEPOLIA_TREASURY, generic_v3=ANVIL_V3_ADDR
        )
        with patch("app.services.escrow_service.get_web3", return_value=mock_rpc):
            with pytest.raises(TokenConfigurationError):
                await escrow_service.verify_funding_transaction(db_session, deal, tx_hash, buyer)

    # 2. Unexpected registry exception fails closed in verify_funding_transaction with NO generic fallback
    _configure_sepolia_settings(
        monkeypatch, sepolia_v3=SEPOLIA_V3_ADDR, sepolia_treasury=SEPOLIA_TREASURY, generic_v3=ANVIL_V3_ADDR
    )
    with patch("app.services.escrow_service.get_web3", return_value=mock_rpc), patch(
        "app.services.escrow_service.get_token_registry", side_effect=RuntimeError("registry unavailable")
    ):
        with pytest.raises(RuntimeError, match="registry unavailable"):
            await escrow_service.verify_funding_transaction(db_session, deal, tx_hash, buyer)

    # Set chain_deal_id so sync_deal_state reaches V3 contract address validation
    deal.chain_deal_id = 1
    deal.on_chain_state = EscrowState.FUNDED
    await db_session.commit()

    # 3. Missing/empty Sepolia V3 address & registry errors fail closed in sync_deal_state
    for bad_val in (None, "", "   "):
        _configure_sepolia_settings(
            monkeypatch, sepolia_v3=bad_val, sepolia_treasury=SEPOLIA_TREASURY, generic_v3=ANVIL_V3_ADDR
        )
        with patch("app.services.escrow_service.get_web3", return_value=mock_rpc):
            with pytest.raises(TokenConfigurationError):
                await escrow_service.sync_deal_state(db_session, deal.id, buyer)

    _configure_sepolia_settings(
        monkeypatch, sepolia_v3=SEPOLIA_V3_ADDR, sepolia_treasury=SEPOLIA_TREASURY, generic_v3=ANVIL_V3_ADDR
    )
    with patch("app.services.escrow_service.get_web3", return_value=mock_rpc), patch(
        "app.services.escrow_service.get_token_registry", side_effect=RuntimeError("registry unavailable")
    ):
        with pytest.raises(RuntimeError, match="registry unavailable"):
            await escrow_service.sync_deal_state(db_session, deal.id, buyer)

    # 4. Configured Sepolia V3 address uses SEPOLIA_V3_ADDR cleanly in sync_deal_state (even without V1/V2/generic V3)
    settings = get_settings()
    monkeypatch.setattr(settings, "escrow_contract_address", "")
    monkeypatch.setattr(settings, "escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", None)
    uuid_hash = Web3.keccak(text=str(deal.id))
    ag_hash_bytes = bytes.fromhex(deal.agreement_hash[2:])
    mock_v3 = MagicMock()
    mock_v3.functions.getDeal.return_value.call.return_value = (
        uuid_hash,
        BUYER_WALLET,
        SELLER_WALLET,
        SEPOLIA_USDC,
        int(deal.amount_base_units),
        250,
        SEPOLIA_TREASURY,
        deal.deadline_ts,
        1,  # CONFIRMED
        False,
        ag_hash_bytes,
    )
    with patch("app.services.escrow_service.get_web3", return_value=mock_rpc), patch(
        "app.services.escrow_service.get_escrow_v3_contract", return_value=mock_v3
    ) as mock_get_v3:
        synced = await escrow_service.sync_deal_state(db_session, deal.id, buyer)
        assert synced.on_chain_state == EscrowState.CONFIRMED
        mock_get_v3.assert_called_once_with(mock_rpc, SEPOLIA_V3_ADDR, chain_id=CHAIN_ID_SEPOLIA)


# ═════════════════════════════════════════════════════════════════════════════
# Phase 6.2.2.3.10.6 Remediations: L-01, L-02, L-03 Comprehensive Tests
# ═════════════════════════════════════════════════════════════════════════════


def test_l03_parity_cache_dimensions_eviction_ttl_and_concurrency(monkeypatch):
    clear_v3_parity_cache()
    settings = get_settings()
    monkeypatch.setattr(settings, "web3_rpc_url", "https://user:secret@rpc-a.example.org/v3/key1")
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", None)
    monkeypatch.setattr(settings, "anvil_web3_rpc_url", None)

    # Normalized endpoint identity strips userinfo credentials and keeps no plaintext URL secrets
    id_a = normalize_rpc_endpoint_identity("https://user:secret@rpc-a.example.org/v3/key1")
    assert "secret" not in id_a
    assert "rpc-a.example.org" not in id_a
    assert id_a == normalize_rpc_endpoint_identity("HTTPS://RPC-A.EXAMPLE.ORG:443/v3/key1/")

    w3_sepolia = _make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=SEPOLIA_TREASURY, fee_bps=250)
    w3_anvil = _make_mock_w3(chain_id=CHAIN_ID_ANVIL, treasury=SEPOLIA_TREASURY, fee_bps=250)
    ALT_V3 = Web3.to_checksum_address("0x2222222222222222222222222222222222222222")

    # 1. Explicit TTL caches hits on identical parameters & RPC endpoint
    with patch("app.core.blockchain.get_web3", return_value=w3_sepolia) as gw3_mock:
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=60,
        )
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=60,
        )
        assert w3_sepolia.eth.contract.return_value.functions.treasury.return_value.call.call_count == 1
        assert gw3_mock.call_count == 1

        # 2. RPC URL change misses cache cleanly (no stale reuse across endpoints)
        monkeypatch.setattr(settings, "web3_rpc_url", "https://rpc-b.example.org/v3/key2")
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=60,
        )
        assert w3_sepolia.eth.contract.return_value.functions.treasury.return_value.call.call_count == 2

        # 3. Contract address, expected treasury, and expected fee changes each miss cache
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=ALT_V3,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=60,
        )
        assert w3_sepolia.eth.contract.return_value.functions.treasury.return_value.call.call_count == 3

        w3_alt_treasury = _make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=ALT_TREASURY, fee_bps=250)
        with patch("app.core.blockchain.get_web3", return_value=w3_alt_treasury):
            verify_v3_onchain_treasury_and_fee_parity(
                chain_id=CHAIN_ID_SEPOLIA,
                v3_contract_address=SEPOLIA_V3_ADDR,
                expected_treasury=ALT_TREASURY,
                expected_fee_bps=250,
                ttl_seconds=60,
            )
            assert w3_alt_treasury.eth.contract.return_value.functions.treasury.return_value.call.call_count == 1

        w3_alt_fee = _make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=SEPOLIA_TREASURY, fee_bps=300)
        with patch("app.core.blockchain.get_web3", return_value=w3_alt_fee):
            verify_v3_onchain_treasury_and_fee_parity(
                chain_id=CHAIN_ID_SEPOLIA,
                v3_contract_address=SEPOLIA_V3_ADDR,
                expected_treasury=SEPOLIA_TREASURY,
                expected_fee_bps=300,
                ttl_seconds=60,
            )
            assert w3_alt_fee.eth.contract.return_value.functions.treasury.return_value.call.call_count == 1

    # 4. Chain ID change misses cache
    with patch("app.core.blockchain.get_web3", return_value=w3_anvil):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_ANVIL,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=60,
        )
        assert w3_anvil.eth.contract.return_value.functions.treasury.return_value.call.call_count == 1

    # 5. Monotonic expiration re-queries RPC, and failed check evicts previous cached entry
    clear_v3_parity_cache()
    clock = [100.0]
    with patch("app.core.blockchain.time.monotonic", side_effect=lambda: clock[0]):
        with patch("app.core.blockchain.get_web3", return_value=w3_sepolia):
            verify_v3_onchain_treasury_and_fee_parity(
                chain_id=CHAIN_ID_SEPOLIA,
                v3_contract_address=SEPOLIA_V3_ADDR,
                expected_treasury=SEPOLIA_TREASURY,
                expected_fee_bps=250,
                ttl_seconds=10,
            )
            before_calls = w3_sepolia.eth.contract.return_value.functions.treasury.return_value.call.call_count
            clock[0] = 109.0
            verify_v3_onchain_treasury_and_fee_parity(
                chain_id=CHAIN_ID_SEPOLIA,
                v3_contract_address=SEPOLIA_V3_ADDR,
                expected_treasury=SEPOLIA_TREASURY,
                expected_fee_bps=250,
                ttl_seconds=10,
            )
            assert w3_sepolia.eth.contract.return_value.functions.treasury.return_value.call.call_count == before_calls

            # Expired at t=111 -> re-queries and evicts prior entry if failed
            clock[0] = 111.0
        with patch(
            "app.core.blockchain.get_web3",
            return_value=_make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=ALT_TREASURY, fee_bps=250),
        ):
            with pytest.raises(ValueError, match="Treasury configuration mismatch"):
                verify_v3_onchain_treasury_and_fee_parity(
                    chain_id=CHAIN_ID_SEPOLIA,
                    v3_contract_address=SEPOLIA_V3_ADDR,
                    expected_treasury=SEPOLIA_TREASURY,
                    expected_fee_bps=250,
                    ttl_seconds=10,
                )
        assert len(blockchain._v3_parity_cache) == 0

    # 6. TokenRegistry.refresh_registry() clears parity cache and caller-supplied w3 bypasses cache
    with patch("app.core.blockchain.get_web3", return_value=w3_sepolia):
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=CHAIN_ID_SEPOLIA,
            v3_contract_address=SEPOLIA_V3_ADDR,
            expected_treasury=SEPOLIA_TREASURY,
            expected_fee_bps=250,
            ttl_seconds=60,
        )
        assert len(blockchain._v3_parity_cache) == 1
        get_token_registry().refresh_registry()
        assert len(blockchain._v3_parity_cache) == 0

    w3_direct = _make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=SEPOLIA_TREASURY, fee_bps=250)
    verify_v3_onchain_treasury_and_fee_parity(
        chain_id=CHAIN_ID_SEPOLIA,
        v3_contract_address=SEPOLIA_V3_ADDR,
        expected_treasury=SEPOLIA_TREASURY,
        expected_fee_bps=250,
        w3=w3_direct,
        ttl_seconds=60,
    )
    verify_v3_onchain_treasury_and_fee_parity(
        chain_id=CHAIN_ID_SEPOLIA,
        v3_contract_address=SEPOLIA_V3_ADDR,
        expected_treasury=SEPOLIA_TREASURY,
        expected_fee_bps=250,
        w3=w3_direct,
        ttl_seconds=60,
    )
    assert len(blockchain._v3_parity_cache) == 0
    assert w3_direct.eth.contract.return_value.functions.treasury.return_value.call.call_count == 2

    # 7. Concurrent callers serialize safely under per-key lock without race
    clear_v3_parity_cache()
    w3_conc = _make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=SEPOLIA_TREASURY, fee_bps=250)
    with patch("app.core.blockchain.get_web3", return_value=w3_conc):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(
                    lambda _: verify_v3_onchain_treasury_and_fee_parity(
                        chain_id=CHAIN_ID_SEPOLIA,
                        v3_contract_address=SEPOLIA_V3_ADDR,
                        expected_treasury=SEPOLIA_TREASURY,
                        expected_fee_bps=250,
                        ttl_seconds=60,
                    ),
                    range(12),
                )
            )
    assert all(r == (SEPOLIA_TREASURY, 250) for r in results)
    assert w3_conc.eth.contract.return_value.functions.treasury.return_value.call.call_count == 1


@pytest.mark.asyncio
async def test_l01_deal_specific_chain_id_consistency(db_session: AsyncSession, monkeypatch):
    buyer, seller, offer = await _seed_sepolia_offer(db_session)

    # Configure app defaults to Anvil (31337), while keeping explicit Sepolia chain settings and RPC URL
    settings = get_settings()
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    monkeypatch.setattr(settings, "web3_rpc_url", "http://127.0.0.1:8545")
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", "https://sepolia.rpc.example")
    monkeypatch.setattr(settings, "anvil_web3_rpc_url", "http://127.0.0.1:8545")
    monkeypatch.setattr(settings, "escrow_v3_contract_address", ANVIL_V3_ADDR)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", ANVIL_V3_ADDR)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", SEPOLIA_V3_ADDR)
    monkeypatch.setattr(settings, "sepolia_treasury_address", SEPOLIA_TREASURY)
    monkeypatch.setattr(settings, "treasury_address", None)
    monkeypatch.setattr(settings, "sepolia_usdc_contract_address", SEPOLIA_USDC)
    monkeypatch.setattr(settings, "platform_fee_bps", 250)
    registry = get_token_registry()
    registry.refresh_registry()
    meta = registry.get_token(CHAIN_ID_SEPOLIA, "USDC")
    registry._tokens[(CHAIN_ID_SEPOLIA, "USDC")] = meta.with_verification(
        trust_level=TrustLevel.VERIFIED,
        on_chain_allowed=True,
        is_funding_permitted=True,
    )

    with patch("app.core.blockchain.get_web3", return_value=_make_mock_w3(chain_id=CHAIN_ID_SEPOLIA, treasury=SEPOLIA_TREASURY, fee_bps=250)):
        sepolia_deal = await escrow_service.get_or_create_draft_deal(db_session, offer.id, requesting_user=buyer)
        b_ch = await consent_service.create_consent_challenge(db_session, buyer, offer.id)
        await consent_service.verify_and_record_consent(
            db_session, buyer, offer.id, b_ch.nonce, _sign_challenge(b_ch, BUYER_PK)
        )
        s_ch = await consent_service.create_consent_challenge(db_session, seller, offer.id)
        await consent_service.verify_and_record_consent(
            db_session, seller, offer.id, s_ch.nonce, _sign_challenge(s_ch, SELLER_PK)
        )
    assert sepolia_deal.chain_id == CHAIN_ID_SEPOLIA
    assert sepolia_deal.contract_address == SEPOLIA_V3_ADDR

    tx_hash = "0x" + "22" * 32
    uuid_hash = Web3.keccak(text=str(sepolia_deal.id))
    ag_hash_bytes = bytes.fromhex(sepolia_deal.agreement_hash[2:])

    # 1. RPC connected to Anvil (31337) rejects Sepolia deal (never reinterprets Sepolia as Anvil)
    mock_anvil_rpc = MagicMock()
    mock_anvil_rpc.is_connected.return_value = True
    mock_anvil_rpc.eth.chain_id = CHAIN_ID_ANVIL
    with patch("app.services.escrow_service.get_web3", return_value=mock_anvil_rpc) as gw3_err:
        with pytest.raises(ValueError, match=f"Expected {CHAIN_ID_SEPOLIA}, got {CHAIN_ID_ANVIL}"):
            await escrow_service.verify_funding_transaction(db_session, sepolia_deal, tx_hash, buyer)
        gw3_err.assert_called_with(rpc_url="https://sepolia.rpc.example")

    # 2. Valid Sepolia RPC succeeds for Sepolia deal EVEN WHEN settings.chain_id == ANVIL (31337)
    mock_sep_rpc = MagicMock()
    mock_sep_rpc.is_connected.return_value = True
    mock_sep_rpc.eth.chain_id = CHAIN_ID_SEPOLIA
    mock_sep_rpc.eth.get_transaction.return_value = {
        "blockNumber": 200,
        "chainId": CHAIN_ID_SEPOLIA,
        "to": SEPOLIA_V3_ADDR,
        "from": BUYER_WALLET,
        "value": 0,
    }
    mock_sep_rpc.eth.get_transaction_receipt.return_value = {
        "blockNumber": 200,
        "status": 1,
        "to": SEPOLIA_V3_ADDR,
        "logs": [],
    }
    mock_sep_erc20 = MagicMock()
    mock_sep_erc20.events.Transfer.return_value.process_receipt.return_value = [
        {
            "address": SEPOLIA_USDC,
            "args": {
                "from": BUYER_WALLET,
                "to": SEPOLIA_V3_ADDR,
                "value": int(sepolia_deal.amount_base_units),
            },
        }
    ]
    mock_sep_rpc.eth.contract.return_value = mock_sep_erc20
    mock_sep_v3 = MagicMock()
    mock_sep_v3.events.DealFunded.return_value.process_receipt.return_value = [
        {
            "address": SEPOLIA_V3_ADDR,
            "args": {
                "chainDealId": 77,
                "dealUuidHash": uuid_hash,
                "buyer": BUYER_WALLET,
                "seller": SELLER_WALLET,
                "token": SEPOLIA_USDC,
                "amount": int(sepolia_deal.amount_base_units),
                "feeBps": 250,
                "treasury": SEPOLIA_TREASURY,
                "deliveryDeadline": sepolia_deal.deadline_ts,
                "agreementHash": ag_hash_bytes,
                "agreementVersion": 1,
            },
        }
    ]
    mock_sep_v3.functions.getDeal.return_value.call.side_effect = [
        (
            uuid_hash,
            BUYER_WALLET,
            SELLER_WALLET,
            SEPOLIA_USDC,
            int(sepolia_deal.amount_base_units),
            250,
            SEPOLIA_TREASURY,
            sepolia_deal.deadline_ts,
            0,  # FUNDED for verify_funding_transaction
            False,
            ag_hash_bytes,
        ),
        (
            uuid_hash,
            BUYER_WALLET,
            SELLER_WALLET,
            SEPOLIA_USDC,
            int(sepolia_deal.amount_base_units),
            250,
            SEPOLIA_TREASURY,
            sepolia_deal.deadline_ts,
            1,  # CONFIRMED for sync_deal_state
            False,
            ag_hash_bytes,
        ),
    ]

    with patch("app.services.escrow_service.get_web3", return_value=mock_sep_rpc) as gw3_ok, patch(
        "app.services.escrow_service.get_escrow_v3_contract", return_value=mock_sep_v3
    ) as get_v3_ok:
        verified = await escrow_service.verify_funding_transaction(db_session, sepolia_deal, tx_hash, buyer)
        assert verified.on_chain_state == EscrowState.FUNDED
        assert verified.contract_address == SEPOLIA_V3_ADDR
        gw3_ok.assert_called_with(rpc_url="https://sepolia.rpc.example")
        get_v3_ok.assert_called_with(mock_sep_rpc, SEPOLIA_V3_ADDR, chain_id=CHAIN_ID_SEPOLIA)

        synced = await escrow_service.sync_deal_state(db_session, sepolia_deal.id, buyer)
        assert synced.on_chain_state == EscrowState.CONFIRMED
        get_v3_ok.assert_called_with(mock_sep_rpc, SEPOLIA_V3_ADDR, chain_id=CHAIN_ID_SEPOLIA)

    # 3. Missing Sepolia V3 address fails closed for Sepolia deal even when Anvil settings are populated
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", None)
    get_token_registry().refresh_registry()
    with patch("app.services.escrow_service.get_web3", return_value=mock_sep_rpc):
        with pytest.raises(TokenConfigurationError):
            await escrow_service.sync_deal_state(db_session, sepolia_deal.id, buyer)

    # 4. Unsupported deal.chain_id fails explicitly
    sepolia_deal.chain_id = 999999
    await db_session.commit()
    with pytest.raises(UnsupportedChainError):
        await escrow_service.sync_deal_state(db_session, sepolia_deal.id, buyer)

    # 5. V3 deal missing chain_id fails closed in both sync_deal_state and verify_funding_transaction
    sepolia_deal.chain_id = None
    await db_session.commit()
    with pytest.raises(ValueError, match="missing chain_id"):
        await escrow_service.sync_deal_state(db_session, sepolia_deal.id, buyer)
    with pytest.raises(ValueError, match="missing chain_id"):
        await escrow_service.verify_funding_transaction(db_session, sepolia_deal, tx_hash, buyer)

    # 6. Anvil deal verified cleanly using Anvil RPC & V3 address even when settings.chain_id == SEPOLIA
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    anvil_deal = EscrowDeal(
        id=uuid.uuid4(),
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        chain_deal_id=88,
        amount_eth=1.0,
        deadline_ts=int(time.time()) + 86400,
        agreement_hash="0x" + "ab" * 32,
        chain_id=CHAIN_ID_ANVIL,
        token_address=ETH_SENTINEL_ADDRESS,
        token_symbol="ETH",
        token_decimals=18,
        amount_base_units="1000000000000000000",
        fee_bps=250,
        treasury_address=ANVIL_DEFAULT_TREASURY_ADDRESS,
        contract_version="v3",
        contract_address=ANVIL_V3_ADDR,
        on_chain_state=EscrowState.FUNDED,
    )
    # Use a distinct dummy offer to satisfy unique(offer_id)
    req_anvil = Requirement(
        buyer_id=buyer.id,
        title="Anvil Mixed Test",
        description="Test requirement",
        category="security",
        currency="ETH",
        token_address=ETH_SENTINEL_ADDRESS,
        token_decimals=18,
    )
    db_session.add(req_anvil)
    await db_session.commit()
    await db_session.refresh(req_anvil)
    offer_anvil = Offer(
        requirement_id=req_anvil.id,
        seller_id=seller.id,
        price_eth=1.0,
        currency="ETH",
        token_address=ETH_SENTINEL_ADDRESS,
        token_decimals=18,
        price_base_units="1000000000000000000",
        delivery_deadline=int(time.time()) + 86400,
        terms="Anvil terms",
        status=OfferStatus.ACCEPTED,
        chain_id=CHAIN_ID_ANVIL,
    )
    db_session.add(offer_anvil)
    await db_session.commit()
    await db_session.refresh(offer_anvil)
    anvil_deal.offer_id = offer_anvil.id
    db_session.add(anvil_deal)
    await db_session.commit()

    mock_anvil_ok = MagicMock()
    mock_anvil_ok.is_connected.return_value = True
    mock_anvil_ok.eth.chain_id = CHAIN_ID_ANVIL
    mock_anvil_v3 = MagicMock()
    mock_anvil_v3.functions.getDeal.return_value.call.return_value = (
        Web3.keccak(text=str(anvil_deal.id)),
        BUYER_WALLET,
        SELLER_WALLET,
        ETH_SENTINEL_ADDRESS,
        1000000000000000000,
        250,
        ANVIL_DEFAULT_TREASURY_ADDRESS,
        anvil_deal.deadline_ts,
        1,
        False,
        bytes.fromhex(anvil_deal.agreement_hash[2:]),
    )
    with patch("app.services.escrow_service.get_web3", return_value=mock_anvil_ok) as gw3_anvil, patch(
        "app.services.escrow_service.get_escrow_v3_contract", return_value=mock_anvil_v3
    ) as get_v3_anvil:
        synced_anvil = await escrow_service.sync_deal_state(db_session, anvil_deal.id, buyer)
        assert synced_anvil.on_chain_state == EscrowState.CONFIRMED
        gw3_anvil.assert_called_once_with()
        get_v3_anvil.assert_called_once_with(mock_anvil_ok, ANVIL_V3_ADDR, chain_id=CHAIN_ID_ANVIL)


def test_l02_v1_and_v2_anvil_addresses_never_exposed_on_sepolia(monkeypatch):
    settings = get_settings()

    # 1. Mixed generic/local configuration on Sepolia: generic V1/V2 hold local Anvil addresses, Sepolia V1/V2 unset
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", "https://sepolia.rpc.example")
    monkeypatch.setattr(settings, "escrow_contract_address", ANVIL_DEFAULT_V1_CONTRACT_ADDRESS)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", ANVIL_DEFAULT_V2_CONTRACT_ADDRESS)
    monkeypatch.setattr(settings, "anvil_escrow_contract_address", ANVIL_DEFAULT_V1_CONTRACT_ADDRESS)
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", SEPOLIA_V3_ADDR)
    get_token_registry().refresh_registry()

    info = escrow_service.get_contract_info()
    assert info["chain_id"] == CHAIN_ID_SEPOLIA
    assert info["address"] is None
    assert info["v2_address"] is None
    assert info["v3_address"] == SEPOLIA_V3_ADDR

    # 2. Bare Settings defaults (without local .env) + missing generic return None on Sepolia (no Anvil leak)
    s_default_sep = Settings(
        _env_file=None,
        chain_id=CHAIN_ID_SEPOLIA,
        sepolia_escrow_v3_contract_address=SEPOLIA_V3_ADDR,
    )
    assert s_default_sep.escrow_contract_address is None
    assert resolve_v1_contract_address(CHAIN_ID_SEPOLIA, s_default_sep) is None
    assert resolve_v2_contract_address(CHAIN_ID_SEPOLIA, s_default_sep) is None

    # 3. Explicitly configuring Anvil default as sepolia_escrow_contract_address fails closed
    s_bad_sep_v1 = Settings(
        _env_file=None,
        chain_id=CHAIN_ID_SEPOLIA,
        sepolia_escrow_contract_address=ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
    )
    with pytest.raises(ValueError, match="local Anvil V1 default"):
        resolve_v1_contract_address(CHAIN_ID_SEPOLIA, s_bad_sep_v1)

    # 4. Anvil (31337) preserves local V1 default when generic is unset
    s_default_anvil = Settings(_env_file=None, chain_id=CHAIN_ID_ANVIL)
    assert resolve_v1_contract_address(CHAIN_ID_ANVIL, s_default_anvil) == ANVIL_DEFAULT_V1_CONTRACT_ADDRESS

    # 5. Explicit non-Anvil Sepolia V1 resolves cleanly and never substitutes for V2/V3
    SEP_EXPLICIT_V1 = Web3.to_checksum_address("0x4444444444444444444444444444444444444444")
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    monkeypatch.setattr(settings, "sepolia_escrow_contract_address", SEP_EXPLICIT_V1)
    monkeypatch.setattr(settings, "escrow_contract_address", ANVIL_DEFAULT_V1_CONTRACT_ADDRESS)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", SEPOLIA_V3_ADDR)
    get_token_registry().refresh_registry()

    info_sep_v1 = escrow_service.get_contract_info()
    assert info_sep_v1["address"] == SEP_EXPLICIT_V1
    assert info_sep_v1["v2_address"] is None
    assert info_sep_v1["v3_address"] == SEPOLIA_V3_ADDR

    # 6. Conflicting non-Anvil Sepolia V1 overrides reject explicitly
    ALT_SEP_V1 = Web3.to_checksum_address("0x5555555555555555555555555555555555555555")
    s_conflict_v1 = Settings(
        _env_file=None,
        chain_id=CHAIN_ID_SEPOLIA,
        sepolia_escrow_contract_address=SEP_EXPLICIT_V1,
        escrow_contract_address=ALT_SEP_V1,
    )
    with pytest.raises(ValueError, match="Conflicting Sepolia V1"):
        resolve_v1_contract_address(CHAIN_ID_SEPOLIA, s_conflict_v1)

    # 7. Missing V3 on Sepolia still fails closed in get_contract_info() even when V1 is configured
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", None)
    get_token_registry().refresh_registry()
    with pytest.raises(TokenConfigurationError):
        escrow_service.get_contract_info()


# ═════════════════════════════════════════════════════════════════════════════
# Phase 6.2.2.3.10.8 Remediations: L-10.7-01 & L-10.7-02 Tests
# ═════════════════════════════════════════════════════════════════════════════


def test_l10_7_01_chain_aware_rpc_and_credential_redaction(monkeypatch):
    # 1. Legitimate public endpoints remain uncorrupted
    assert sanitize_rpc_url("http://127.0.0.1:8545") == "http://127.0.0.1:8545"
    assert sanitize_rpc_url("https://rpc.sepolia.org") == "https://rpc.sepolia.org"
    assert sanitize_rpc_url("https://rpc.ankr.com/eth_sepolia") == "https://rpc.ankr.com/eth_sepolia"

    # 2. Userinfo credentials are stripped completely
    san_userinfo = sanitize_rpc_url("https://syntheticuser:syntheticpass99@sepolia.example.org:8545/rpc")
    assert "syntheticuser" not in san_userinfo
    assert "syntheticpass99" not in san_userinfo
    assert san_userinfo == "https://sepolia.example.org:8545/rpc"

    # 3. API-key path segments (e.g. Infura/Alchemy/Ankr-style tokens) are redacted
    san_infura = sanitize_rpc_url("https://sepolia.example.io/v3/synthInfuraKey12345")
    assert "synthInfuraKey12345" not in san_infura
    assert san_infura == "https://sepolia.example.io/v3/[REDACTED]"

    san_hex = sanitize_rpc_url("https://node.example.pro/abcdef0123456789abcdef0123456789")
    assert "abcdef0123456789" not in san_hex
    assert san_hex == "https://node.example.pro/[REDACTED]"

    # 4. API-key query parameters are redacted while benign query params remain readable
    san_query = sanitize_rpc_url("https://rpc.example.org/sepolia?apikey=synthQuerySecret99&network=sepolia")
    assert "synthQuerySecret99" not in san_query
    assert san_query == "https://rpc.example.org/sepolia?apikey=[REDACTED]&network=sepolia"

    # 5. Multiple credential patterns in one URL (userinfo + path secret + query secret) are all redacted
    combined_raw = "https://rpcuser:rpcpass123@sepolia.example.io/v2/synthPathSecret7890?api_key=synthQuerySecretXYZ&chain=sepolia"
    san_combined = sanitize_rpc_url(combined_raw)
    for leak in ("rpcuser", "rpcpass123", "synthPathSecret7890", "synthQuerySecretXYZ"):
        assert leak not in san_combined
    assert san_combined == "https://sepolia.example.io/v2/[REDACTED]?api_key=[REDACTED]&chain=sepolia"

    # 6. Malformed or non-HTTP URLs never leak their raw contents
    for bad_url in (
        "ftp://u:secretpass@badhost.example/key",
        "not-a-valid-url-with-secretToken12345",
        "https://[broken-ipv6/secretToken999",
        "",
    ):
        san_bad = sanitize_rpc_url(bad_url)
        assert san_bad == "[REDACTED_INVALID_RPC_URL]"
        assert "secret" not in san_bad.lower()

    # 7. Sepolia get_contract_info() & check_blockchain_health() resolve SEPOLIA_WEB3_RPC_URL,
    #    redact credentials externally, preserve schema keys, and use the REAL raw URL internally.
    settings = get_settings()
    _configure_sepolia_settings(
        monkeypatch,
        sepolia_v3=SEPOLIA_V3_ADDR,
        sepolia_treasury=SEPOLIA_TREASURY,
        sepolia_rpc_url=combined_raw,
    )
    monkeypatch.setattr(settings, "web3_rpc_url", "http://127.0.0.1:8545")
    monkeypatch.setattr(settings, "anvil_web3_rpc_url", "http://127.0.0.1:8545")
    monkeypatch.setattr(settings, "sepolia_escrow_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", None)

    info = escrow_service.get_contract_info()
    assert set(["address", "v2_address", "v3_address", "rpc_url", "chain_id", "abi", "v3_abi", "configured"]).issubset(
        info.keys()
    )
    assert info["chain_id"] == CHAIN_ID_SEPOLIA
    assert info["v3_address"] == SEPOLIA_V3_ADDR
    assert info["rpc_url"] == "https://sepolia.example.io/v2/[REDACTED]?api_key=[REDACTED]&chain=sepolia"
    for leak in ("rpcuser", "rpcpass123", "synthPathSecret7890", "synthQuerySecretXYZ"):
        assert leak not in info["rpc_url"]

    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = True
    mock_w3.eth.chain_id = CHAIN_ID_SEPOLIA
    with patch("app.core.blockchain.get_web3", return_value=mock_w3) as gw3_health:
        health = check_blockchain_health()
        # Internal connection used the actual configured SEPOLIA_WEB3_RPC_URL
        gw3_health.assert_called_once_with(rpc_url=combined_raw)
        assert health["rpc_url"] == "https://sepolia.example.io/v2/[REDACTED]?api_key=[REDACTED]&chain=sepolia"
        assert health["connected"] is True
        assert health["chain_id_matches"] is True
        for leak in ("rpcuser", "rpcpass123", "synthPathSecret7890", "synthQuerySecretXYZ"):
            assert leak not in health["rpc_url"]

    # 8. Anvil uses configured anvil_web3_rpc_url
    s_anvil = Settings(
        _env_file=None,
        chain_id=CHAIN_ID_ANVIL,
        web3_rpc_url="http://127.0.0.1:8545",
        anvil_web3_rpc_url="http://127.0.0.1:9545",
    )
    assert resolve_rpc_url_for_chain(CHAIN_ID_ANVIL, s_anvil) == "http://127.0.0.1:9545"

    # 9. Missing/localhost Sepolia RPC fails closed (does not return Anvil localhost URL for Sepolia)
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", None)
    monkeypatch.setattr(settings, "web3_rpc_url", "http://127.0.0.1:8545")
    with pytest.raises(ValueError, match="Sepolia Web3 RPC URL is not configured"):
        resolve_rpc_url_for_chain(CHAIN_ID_SEPOLIA, settings)
    with pytest.raises(ValueError, match="Sepolia Web3 RPC URL is not configured"):
        escrow_service.get_contract_info()


@pytest.mark.asyncio
async def test_l10_7_02_v2_deal_chain_payload_and_contract_version_resolution(db_session: AsyncSession, monkeypatch):
    buyer = User(
        email=f"l1072_b_{uuid.uuid4().hex[:6]}@example.com",
        display_name="V2 Buyer",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=BUYER_WALLET,
    )
    seller = User(
        email=f"l1072_s_{uuid.uuid4().hex[:6]}@example.com",
        display_name="V2 Seller",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=SELLER_WALLET,
    )
    db_session.add_all([buyer, seller])
    await db_session.commit()
    await db_session.refresh(buyer)
    await db_session.refresh(seller)

    SEP_V2 = Web3.to_checksum_address("0x6666666666666666666666666666666666666666")
    ANVIL_V2 = V2_ADDR
    ALT_SEP_V2 = Web3.to_checksum_address("0x9999999999999999999999999999999999999999")
    settings = get_settings()

    # Helper to create signed V2 deal on a specific chain_id
    async def _create_consented_v2_deal(deal_chain_id: int, verifying_contract: str) -> EscrowDeal:
        req = Requirement(
            buyer_id=buyer.id,
            title=f"V2 Req {deal_chain_id}",
            description="L-10.7-02 V2 chain test",
            category="security",
            currency="ETH",
            token_address=ETH_SENTINEL_ADDRESS,
            token_decimals=18,
        )
        db_session.add(req)
        await db_session.commit()
        await db_session.refresh(req)

        offer = Offer(
            requirement_id=req.id,
            seller_id=seller.id,
            price_eth=1.0,
            currency="ETH",
            token_address=ETH_SENTINEL_ADDRESS,
            token_decimals=18,
            price_base_units=str(10**18),
            delivery_deadline=int(time.time()) + 86400,
            terms="V2 ETH terms",
            status=OfferStatus.ACCEPTED,
            chain_id=deal_chain_id,
        )
        db_session.add(offer)
        await db_session.commit()
        await db_session.refresh(offer)

        deal = await escrow_service.create_escrow_deal_record(
            db_session,
            buyer_id=buyer.id,
            seller_id=seller.id,
            data=EscrowDealCreate(offer_id=offer.id, contract_version="v2"),
            offer=offer,
            requirement=req,
        )
        deal.chain_id = deal_chain_id
        await db_session.commit()

        for u, pk in ((buyer, BUYER_PK), (seller, SELLER_PK)):
            ch = await consent_service.create_consent_challenge(db_session, u, offer.id, deal_id=deal.id)
            assert ch.domain["chainId"] == deal_chain_id
            assert ch.domain["verifyingContract"] == verifying_contract
            signable = encode_typed_data(
                domain_data=ch.domain,
                message_types={"AgreementConsent": ch.types["AgreementConsent"]},
                message_data=ch.message,
            )
            sig = Account.sign_message(signable, private_key=pk).signature.hex()
            await consent_service.verify_and_record_consent(db_session, u, offer.id, ch.nonce, sig)
        return deal

    # 1. V2 deal on Anvil while settings.chain_id == Sepolia
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", ANVIL_V2)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", SEP_V2)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", None)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", None)
    get_token_registry().refresh_registry()

    anvil_v2_deal = await _create_consented_v2_deal(CHAIN_ID_ANVIL, ANVIL_V2)
    payload_anvil = await consent_service.get_contract_funding_payload(db_session, anvil_v2_deal.id, buyer)
    assert payload_anvil.contract_version == "v2"
    assert payload_anvil.contract_address == ANVIL_V2

    # 2. V2 deal on Sepolia while settings.chain_id == Anvil
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    sep_v2_deal = await _create_consented_v2_deal(CHAIN_ID_SEPOLIA, SEP_V2)
    payload_sep = await consent_service.get_contract_funding_payload(db_session, sep_v2_deal.id, buyer)
    assert payload_sep.contract_version == "v2"
    assert payload_sep.contract_address == SEP_V2

    # 3. Missing chain-specific Sepolia V2 fails closed (never falls back to Anvil V2 default)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", ANVIL_DEFAULT_V2_CONTRACT_ADDRESS)
    with pytest.raises(consent_service.ConfigurationError, match="not configured"):
        await consent_service.get_contract_funding_payload(db_session, sep_v2_deal.id, buyer)

    # 4. Contract-version resolution: unversioned Sepolia ETH offer ignores Anvil V2 defaults -> resolves V1
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", ANVIL_DEFAULT_V2_CONTRACT_ADDRESS)
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", ALT_SEP_V2)
    assert escrow_service.resolve_contract_version(currency="ETH", chain_id=CHAIN_ID_SEPOLIA) == "v1"

    # 5. Legacy unversioned V1 & V2 detection on Anvil preserved cleanly
    monkeypatch.setattr(settings, "escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", ANVIL_V2)
    assert escrow_service.resolve_contract_version(currency="ETH", chain_id=CHAIN_ID_ANVIL) == "v2"
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", None)
    assert escrow_service.resolve_contract_version(currency="ETH", chain_id=CHAIN_ID_ANVIL) == "v1"

    # 6. Explicit persisted deal_version is preserved
    assert (
        escrow_service.resolve_contract_version(currency="ETH", deal_version="v2", chain_id=CHAIN_ID_SEPOLIA)
        == "v2"
    )

    # 7. Unsupported deal chain rejected explicitly
    with pytest.raises(UnsupportedChainError):
        escrow_service.resolve_contract_version(currency="ETH", chain_id=999999)
    sep_v2_deal.chain_id = 999999
    await db_session.commit()
    with pytest.raises(UnsupportedChainError):
        await consent_service.get_contract_funding_payload(db_session, sep_v2_deal.id, buyer)

    # 8. No V1->V2 or V1->V3 substitution when V2 missing on Sepolia
    with pytest.raises(consent_service.ConfigurationError):
        consent_service.get_configured_v2_address(required=True, chain_id=CHAIN_ID_SEPOLIA)


# ═════════════════════════════════════════════════════════════════════════════
# Phase 6.2.2.3.10.10 Remediations: AUD-10.9-01 & AUD-10.9-02 Tests
# ═════════════════════════════════════════════════════════════════════════════


def test_aud10_9_01_comprehensive_url_redaction():
    # 1. Legitimate public endpoints without secrets are preserved
    for pub_url, expected in (
        ("http://127.0.0.1:8545", "http://127.0.0.1:8545"),
        ("https://rpc.sepolia.org", "https://rpc.sepolia.org"),
        ("https://rpc.ankr.com/eth_sepolia", "https://rpc.ankr.com/eth_sepolia"),
        ("https://eth-sepolia.publicnode.com", "https://eth-sepolia.publicnode.com"),
    ):
        assert sanitize_rpc_url(pub_url) == expected

    # 2. Uppercase and lowercase UUID-style API keys (e.g. BlastAPI)
    assert (
        sanitize_rpc_url("https://eth-sepolia.blastapi.io/12345678-ABCD-1234-ABCD-1234567890AB")
        == "https://eth-sepolia.blastapi.io/[REDACTED]"
    )
    assert (
        sanitize_rpc_url("https://eth-sepolia.blastapi.io/12345678-abcd-1234-abcd-1234567890ab")
        == "https://eth-sepolia.blastapi.io/[REDACTED]"
    )

    # 3. Uppercase hexadecimal API key
    assert (
        sanitize_rpc_url("https://node.example.pro/ABCDEF0123456789ABCDEF0123456789")
        == "https://node.example.pro/[REDACTED]"
    )

    # 4. Percent-encoded `-`, mixed-case percent encoding, and repeated bounded encoding
    assert (
        sanitize_rpc_url("https://rpc.example.com/path/secret%2Dtoken%2D1234567890abcdef")
        == "https://rpc.example.com/path/[REDACTED]"
    )
    assert (
        sanitize_rpc_url("https://rpc.example.com/path/secret%2dToken%2D1234567890abcdef")
        == "https://rpc.example.com/path/[REDACTED]"
    )
    assert (
        sanitize_rpc_url("https://rpc.example.com/path/secret%252Dtoken%252D1234567890abcdef")
        == "https://rpc.example.com/path/[REDACTED]"
    )

    # 5. Percent-encoded credential namespace triggers child token redaction
    assert (
        sanitize_rpc_url("https://rpc.example.com/api%2Dkey/mysecret1")
        == "https://rpc.example.com/api%2Dkey/[REDACTED]"
    )

    # 6. Sensitive uppercase & duplicate query parameters + IPv6 host + userinfo
    assert (
        sanitize_rpc_url("https://rpc.example.org/sepolia?API_KEY=synthUpperSecret99&network=sepolia")
        == "https://rpc.example.org/sepolia?API_KEY=[REDACTED]&network=sepolia"
    )
    assert (
        sanitize_rpc_url("https://rpc.example.org/?apikey=synthFirst11&apikey=synthSecond22&chain=sepolia")
        == "https://rpc.example.org/?apikey=[REDACTED]&apikey=[REDACTED]&chain=sepolia"
    )
    assert (
        sanitize_rpc_url("https://[2001:db8::1]:8545/v3/synthIPv6Key12345")
        == "https://[2001:db8::1]:8545/v3/[REDACTED]"
    )
    san_compound = sanitize_rpc_url(
        "https://synthUser:synthPass99@eth-sepolia.example.io:8443/v2/synthPathSecret7890?api_key=synthQuerySecret99&net=sep"
    )
    for leak in ("synthUser", "synthPass99", "synthPathSecret7890", "synthQuerySecret99"):
        assert leak not in san_compound
    assert san_compound == "https://eth-sepolia.example.io:8443/v2/[REDACTED]?api_key=[REDACTED]&net=sep"

    # 7. Malformed and non-HTTP URLs never leak raw content
    for bad in ("ftp://user:synthPass@host/v3/synthKey", "not a url /secret%2Dtoken", ""):
        assert sanitize_rpc_url(bad) == "[REDACTED_INVALID_RPC_URL]"


@pytest.mark.asyncio
async def test_aud10_9_01_exception_scrubbing_and_service_propagation(
    db_session: AsyncSession, client, monkeypatch, caplog
):
    raw_rpc = "https://synthRpcUser:synthRpcPass99@sepolia.example.io:443/v3/synthInfuraSecret88?api_key=synthQueryTok77&chain=sepolia"
    blast_rpc = "https://eth-sepolia.blastapi.io/12345678-ABCD-1234-ABCD-1234567890AB"
    encoded_rpc = "https://rpc.example.com/path/secret%2Dtoken%2D1234567890abcdef"
    settings = get_settings()
    _configure_sepolia_settings(
        monkeypatch,
        sepolia_v3=SEPOLIA_V3_ADDR,
        sepolia_treasury=SEPOLIA_TREASURY,
        sepolia_rpc_url=raw_rpc,
    )
    monkeypatch.setattr(settings, "sepolia_usdc_contract_address", Web3.to_checksum_address("0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238"))
    get_token_registry().refresh_registry()

    secrets = (
        "synthRpcUser",
        "synthRpcPass99",
        "synthInfuraSecret88",
        "synthQueryTok77",
        "12345678-ABCD-1234-ABCD-1234567890AB",
        "secret-token-1234567890abcdef",
        "secret%2Dtoken%2D1234567890abcdef",
    )

    # 1. Adversarial exception formats scrubbed cleanly while diagnostics survive
    exception_samples = [
        f"401 Unauthorized for url: {raw_rpc}",
        "401 Unauthorized for url: https://sepolia.example.io/v3/synthInfuraSecret88?api_key=synthQueryTok77&chain=sepolia",
        "HTTPSConnectionPool(host='SEPOLIA.EXAMPLE.IO', port=443): failed on https://SEPOLIA.EXAMPLE.IO:443/v3/synthInfuraSecret88",
        "RPC error from eth-sepolia.blastapi.io/12345678-ABCD-1234-ABCD-1234567890AB",
        "Connection reset on sepolia.example.io:443/v3/synthInfuraSecret88",
        "Decoded path error: https://rpc.example.com/path/secret-token-1234567890abcdef",
        "Partial query rejected: ?api_key=synthQueryTok77&chain=sepolia",
        "Host tail: https://eth-sepolia.blastapi.io/12345678-ABCD-1234-ABCD-1234567890AB",
    ]
    for sample in exception_samples:
        cleaned = scrub_rpc_secrets(sample, [raw_rpc, blast_rpc, encoded_rpc])
        for leak in secrets:
            assert leak not in cleaned
        assert len(cleaned) > 0

    # Nested / chained exception text scrubbed safely
    try:
        try:
            raise ConnectionError(f"Upstream denied {raw_rpc}")
        except ConnectionError as inner:
            raise RuntimeError(f"Provider call failed: {inner}") from inner
    except RuntimeError as chained:
        scrubbed_chain = scrub_rpc_secrets(str(chained), raw_rpc)
        for leak in ("synthRpcUser", "synthRpcPass99", "synthInfuraSecret88", "synthQueryTok77"):
            assert leak not in scrubbed_chain
        assert "Provider call failed" in scrubbed_chain

    # 2. Internal get_web3 retains REAL authenticated URL while get_contract_info() / health sanitize
    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = True
    mock_w3.eth.chain_id = CHAIN_ID_SEPOLIA
    with patch("app.core.blockchain.get_web3", return_value=mock_w3) as gw3_health:
        health = check_blockchain_health()
        gw3_health.assert_called_once_with(rpc_url=raw_rpc)
        info = escrow_service.get_contract_info()
        for leak in ("synthRpcUser", "synthRpcPass99", "synthInfuraSecret88", "synthQueryTok77"):
            assert leak not in health["rpc_url"]
            assert leak not in info["rpc_url"]

    # 3. verify_v3_onchain_treasury_and_fee_parity scrubs get_code & treasury().call() RPC exceptions
    failing_w3 = MagicMock()
    failing_w3.is_connected.return_value = True
    failing_w3.eth.chain_id = CHAIN_ID_SEPOLIA
    failing_w3.eth.get_code.side_effect = RuntimeError(
        "401 Client Error: Unauthorized for url: https://SEPOLIA.EXAMPLE.IO/v3/synthInfuraSecret88?api_key=synthQueryTok77"
    )
    with patch("app.core.blockchain.get_web3", return_value=failing_w3):
        with pytest.raises(ValueError) as exc_info:
            verify_v3_onchain_treasury_and_fee_parity(
                chain_id=CHAIN_ID_SEPOLIA,
                v3_contract_address=SEPOLIA_V3_ADDR,
                expected_treasury=SEPOLIA_TREASURY,
                expected_fee_bps=250,
            )
    for leak in ("synthRpcUser", "synthRpcPass99", "synthInfuraSecret88", "synthQueryTok77"):
        assert leak not in str(exc_info.value)

    # 4. TokenRegistry.verify_token_on_chain & ensure_verified_for_funding scrub errors and logs
    caplog.clear()
    token_w3 = MagicMock()
    token_w3.is_connected.return_value = True
    token_w3.eth.chain_id = CHAIN_ID_SEPOLIA
    token_w3.eth.get_code.return_value = b"\x60\x80"
    erc20_mock = MagicMock()
    erc20_mock.functions.decimals.return_value.call.side_effect = RuntimeError(
        "502 Bad Gateway on sepolia.example.io:443/v3/synthInfuraSecret88?api_key=synthQueryTok77"
    )
    v3_allow_mock = MagicMock()
    token_w3.eth.contract.side_effect = [v3_allow_mock, erc20_mock]
    with patch("app.core.token_registry.get_web3", return_value=token_w3):
        with pytest.raises(VerificationError) as tok_exc:
            get_token_registry().ensure_verified_for_funding(CHAIN_ID_SEPOLIA, "USDC")
    meta_failed = get_token_registry().get_token(CHAIN_ID_SEPOLIA, "USDC")
    for leak in ("synthRpcUser", "synthRpcPass99", "synthInfuraSecret88", "synthQueryTok77"):
        assert leak not in str(tok_exc.value)
        assert leak not in (meta_failed.verification_failure_reason or "")
        assert leak not in caplog.text

    # 5. HTTP /deals/{deal_id}/sync & consent_service._verify_v3_tx_and_receipt scrub RPC failures
    buyer = User(
        email=f"scrub_b_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Scrub Buyer",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=BUYER_WALLET,
    )
    seller = User(
        email=f"scrub_s_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Scrub Seller",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=SELLER_WALLET,
    )
    db_session.add_all([buyer, seller])
    await db_session.commit()
    await db_session.refresh(buyer)
    await db_session.refresh(seller)

    req = Requirement(
        buyer_id=buyer.id,
        title="Scrub Req",
        description="AUD-10.9-01 HTTP scrub test",
        category="security",
        currency="ETH",
        token_address=ETH_SENTINEL_ADDRESS,
        token_decimals=18,
    )
    db_session.add(req)
    await db_session.commit()
    await db_session.refresh(req)

    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=1.0,
        currency="ETH",
        token_address=ETH_SENTINEL_ADDRESS,
        token_decimals=18,
        price_base_units=str(10**18),
        delivery_deadline=int(time.time()) + 86400,
        terms="Scrub terms",
        status=OfferStatus.ACCEPTED,
        chain_id=CHAIN_ID_SEPOLIA,
    )
    db_session.add(offer)
    await db_session.commit()
    await db_session.refresh(offer)

    deal = EscrowDeal(
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        amount_eth=1.0,
        deadline_ts=offer.delivery_deadline,
        agreement_hash="0x" + "11" * 32,
        chain_id=CHAIN_ID_SEPOLIA,
        chain_deal_id=7,
        contract_version="v3",
        contract_address=SEPOLIA_V3_ADDR,
        token_address=ETH_SENTINEL_ADDRESS,
        token_symbol="ETH",
        token_decimals=18,
        amount_base_units=str(10**18),
        fee_bps=250,
        treasury_address=SEPOLIA_TREASURY,
        on_chain_state=EscrowState.FUNDED,
    )
    db_session.add(deal)
    await db_session.commit()
    await db_session.refresh(deal)

    sync_w3 = MagicMock()
    sync_w3.is_connected.return_value = True
    type(sync_w3.eth).chain_id = property(
        lambda _: (_ for _ in ()).throw(
            ConnectionError(f"403 Forbidden for url: {raw_rpc}")
        )
    )
    buyer_jwt = create_access_token(str(buyer.id), {"role": "buyer"})
    with patch("app.services.escrow_service.get_web3", return_value=sync_w3):
        resp = await client.post(
            f"/api/v1/escrow/deals/{deal.id}/sync",
            headers={"Authorization": f"Bearer {buyer_jwt}"},
        )
    assert resp.status_code == 400
    body_text = resp.text
    for leak in ("synthRpcUser", "synthRpcPass99", "synthInfuraSecret88", "synthQueryTok77"):
        assert leak not in body_text

    # 6. _verify_v3_tx_and_receipt scrubs RPC get_transaction exceptions
    tx_w3 = MagicMock()
    tx_w3.is_connected.return_value = True
    tx_w3.eth.chain_id = CHAIN_ID_SEPOLIA
    tx_w3.eth.get_transaction.side_effect = RuntimeError(
        "500 Error on ?api_key=synthQueryTok77 and /v3/synthInfuraSecret88"
    )
    with patch("app.services.consent_service.get_web3", return_value=tx_w3):
        with pytest.raises(ValueError) as tx_exc:
            consent_service._verify_v3_tx_and_receipt(
                "0x" + "aa" * 32,
                CHAIN_ID_SEPOLIA,
                SEPOLIA_V3_ADDR,
            )
    for leak in ("synthRpcUser", "synthRpcPass99", "synthInfuraSecret88", "synthQueryTok77"):
        assert leak not in str(tx_exc.value)


@pytest.mark.asyncio
async def test_aud10_9_02_legacy_chain_precedence_and_explicit_v2_no_v1_fallback(
    db_session: AsyncSession, client, monkeypatch
):
    buyer = User(
        email=f"a1092_b_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Legacy B",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=BUYER_WALLET,
    )
    seller = User(
        email=f"a1092_s_{uuid.uuid4().hex[:6]}@example.com",
        display_name="Legacy S",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=SELLER_WALLET,
    )
    db_session.add_all([buyer, seller])
    await db_session.commit()
    await db_session.refresh(buyer)
    await db_session.refresh(seller)

    SEP_V1 = Web3.to_checksum_address("0x4444444444444444444444444444444444444444")
    SEP_V2 = Web3.to_checksum_address("0x6666666666666666666666666666666666666666")
    ANVIL_V2 = V2_ADDR
    settings = get_settings()

    monkeypatch.setattr(settings, "escrow_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_contract_address", V1_ADDR)
    monkeypatch.setattr(settings, "sepolia_escrow_contract_address", SEP_V1)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", ANVIL_V2)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", SEP_V2)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", None)
    get_token_registry().refresh_registry()

    async def _make_legacy_deal(
        *,
        deal_chain_id: int | None,
        offer_chain_id: int | None,
        deal_version: str = "v2",
    ) -> EscrowDeal:
        req = Requirement(
            buyer_id=buyer.id,
            title=f"Legacy Req {deal_chain_id}/{offer_chain_id}",
            description="AUD-10.9-02 test",
            category="security",
            currency="ETH",
            token_address=ETH_SENTINEL_ADDRESS,
            token_decimals=18,
        )
        db_session.add(req)
        await db_session.commit()
        await db_session.refresh(req)

        offer = Offer(
            requirement_id=req.id,
            seller_id=seller.id,
            price_eth=1.0,
            currency="ETH",
            token_address=ETH_SENTINEL_ADDRESS,
            token_decimals=18,
            price_base_units=str(10**18),
            delivery_deadline=int(time.time()) + 86400,
            terms="Legacy ETH terms",
            status=OfferStatus.ACCEPTED,
            chain_id=offer_chain_id,
        )
        db_session.add(offer)
        await db_session.commit()
        await db_session.refresh(offer)

        _, ag_hash = agreement_service.generate_canonical_hash_for_entities(offer, req)
        deal = EscrowDeal(
            offer_id=offer.id,
            buyer_id=buyer.id,
            seller_id=seller.id,
            amount_eth=1.0,
            deadline_ts=offer.delivery_deadline,
            agreement_hash=ag_hash,
            contract_version=deal_version,
            chain_id=deal_chain_id,
            on_chain_state=None,
        )
        db_session.add(deal)
        await db_session.commit()
        await db_session.refresh(deal)
        return deal

    async def _sign_both_and_get_payload(
        deal: EscrowDeal,
        expected_chain: int,
        expected_contract: str,
    ):
        for u, pk in ((buyer, BUYER_PK), (seller, SELLER_PK)):
            ch = await consent_service.create_consent_challenge(db_session, u, deal.offer_id, deal_id=deal.id)
            assert ch.domain["chainId"] == expected_chain
            assert ch.domain["verifyingContract"] == expected_contract
            signable = encode_typed_data(
                domain_data=ch.domain,
                message_types={"AgreementConsent": ch.types["AgreementConsent"]},
                message_data=ch.message,
            )
            sig = Account.sign_message(signable, private_key=pk).signature.hex()
            await consent_service.verify_and_record_consent(
                db_session, u, deal.offer_id, ch.nonce, sig, deal_id=deal.id
            )
        payload = await consent_service.get_contract_funding_payload(db_session, deal.id, buyer)
        assert payload.contract_version == "v2"
        assert payload.contract_address == expected_contract
        return payload

    # Case 1: deal.chain_id=None, offer.chain_id=Anvil (31337), settings.chain_id=Sepolia -> Anvil
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    d_none_anvil = await _make_legacy_deal(deal_chain_id=None, offer_chain_id=CHAIN_ID_ANVIL)
    await _sign_both_and_get_payload(d_none_anvil, CHAIN_ID_ANVIL, ANVIL_V2)

    # Case 2: deal.chain_id=None, offer.chain_id=Sepolia (11155111), settings.chain_id=Anvil -> Sepolia
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    d_none_sep = await _make_legacy_deal(deal_chain_id=None, offer_chain_id=CHAIN_ID_SEPOLIA)
    await _sign_both_and_get_payload(d_none_sep, CHAIN_ID_SEPOLIA, SEP_V2)

    # Case 3: deal.chain_id=Anvil, offer.chain_id=Sepolia -> deal.chain_id wins
    d_anvil_sep = await _make_legacy_deal(deal_chain_id=CHAIN_ID_ANVIL, offer_chain_id=CHAIN_ID_SEPOLIA)
    await _sign_both_and_get_payload(d_anvil_sep, CHAIN_ID_ANVIL, ANVIL_V2)

    # Case 4: deal.chain_id=Sepolia, offer.chain_id=Anvil -> deal.chain_id wins
    d_sep_anvil = await _make_legacy_deal(deal_chain_id=CHAIN_ID_SEPOLIA, offer_chain_id=CHAIN_ID_ANVIL)
    await _sign_both_and_get_payload(d_sep_anvil, CHAIN_ID_SEPOLIA, SEP_V2)

    # Case 5: Both None -> permitted legacy fallback to settings.chain_id on Anvil
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    d_both_none = await _make_legacy_deal(deal_chain_id=None, offer_chain_id=None)
    await _sign_both_and_get_payload(d_both_none, CHAIN_ID_ANVIL, ANVIL_V2)

    # Case 6: Unsupported chain_id rejected across all paths
    d_bad_chain = await _make_legacy_deal(deal_chain_id=999999, offer_chain_id=CHAIN_ID_ANVIL)
    with pytest.raises(UnsupportedChainError):
        await consent_service.get_consent_status(db_session, d_bad_chain.offer_id, deal_id=d_bad_chain.id)
    with pytest.raises(UnsupportedChainError):
        await consent_service.create_consent_challenge(db_session, buyer, d_bad_chain.offer_id, deal_id=d_bad_chain.id)
    with pytest.raises(UnsupportedChainError):
        await consent_service.get_contract_funding_payload(db_session, d_bad_chain.id, buyer)

    # Case 7: Explicit contract_version == "v2" NEVER falls back to V1 when V2 is unconfigured
    # Test both service layer and HTTP API 503 consistency across challenge, verify, and payload
    d_exp_v2_sep = await _make_legacy_deal(deal_chain_id=CHAIN_ID_SEPOLIA, offer_chain_id=CHAIN_ID_SEPOLIA, deal_version="v2")
    # Create valid Sepolia V2 buyer challenge BEFORE clearing Sepolia V2 config to test verify_and_record_consent failure too
    pre_ch = await consent_service.create_consent_challenge(db_session, buyer, d_exp_v2_sep.offer_id, deal_id=d_exp_v2_sep.id)
    signable_pre = encode_typed_data(
        domain_data=pre_ch.domain,
        message_types={"AgreementConsent": pre_ch.types["AgreementConsent"]},
        message_data=pre_ch.message,
    )
    sig_pre = Account.sign_message(signable_pre, private_key=BUYER_PK).signature.hex()

    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_escrow_contract_address", SEP_V1)
    buyer_jwt = create_access_token(str(buyer.id), {"role": "buyer"})
    seller_jwt = create_access_token(str(seller.id), {"role": "seller"})

    # 7a. Challenge fails closed (503 / ConfigurationError), does NOT fall back to SEP_V1
    with pytest.raises(consent_service.ConfigurationError):
        await consent_service.create_consent_challenge(db_session, seller, d_exp_v2_sep.offer_id, deal_id=d_exp_v2_sep.id)
    resp_ch = await client.post(
        f"/api/v1/escrow/deals/{d_exp_v2_sep.id}/consent/challenge",
        headers={"Authorization": f"Bearer {seller_jwt}"},
    )
    assert resp_ch.status_code == 503

    # 7b. Verify fails closed (503 / ConfigurationError), does NOT fall back to SEP_V1
    resp_ver = await client.post(
        f"/api/v1/escrow/deals/{d_exp_v2_sep.id}/consent/verify",
        json={"nonce": pre_ch.nonce, "signature": sig_pre},
        headers={"Authorization": f"Bearer {buyer_jwt}"},
    )
    assert resp_ver.status_code == 503

    # 7c. Funding payload fails closed (503 / ConfigurationError)
    with pytest.raises(consent_service.ConfigurationError):
        await consent_service.get_contract_funding_payload(db_session, d_exp_v2_sep.id, buyer)
    resp_pay = await client.get(
        f"/api/v1/escrow/deals/{d_exp_v2_sep.id}/contract-payload",
        headers={"Authorization": f"Bearer {buyer_jwt}"},
    )
    assert resp_pay.status_code == 503

    # Also verify Anvil explicit V2 fails closed when Anvil V2 is unconfigured while Anvil V1 is configured
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", None)
    d_exp_v2_anvil = await _make_legacy_deal(deal_chain_id=CHAIN_ID_ANVIL, offer_chain_id=CHAIN_ID_ANVIL, deal_version="v2")
    with pytest.raises(consent_service.ConfigurationError):
        await consent_service.create_consent_challenge(db_session, buyer, d_exp_v2_anvil.offer_id, deal_id=d_exp_v2_anvil.id)

    # Case 8: Explicit V1 compatibility preserved cleanly when V1 is configured
    d_exp_v1 = await _make_legacy_deal(deal_chain_id=CHAIN_ID_SEPOLIA, offer_chain_id=CHAIN_ID_SEPOLIA, deal_version="v1")
    v1_ch = await consent_service.create_consent_challenge(db_session, buyer, d_exp_v1.offer_id, deal_id=d_exp_v1.id)
    assert v1_ch.domain["chainId"] == CHAIN_ID_SEPOLIA
    assert v1_ch.domain["verifyingContract"] == SEP_V1


# ═════════════════════════════════════════════════════════════════════════════
# Phase 6.2.2.3.10.12 Remediations: AUD-10.11-01, AUD-10.11-02, AUD-10.11-03
# ═════════════════════════════════════════════════════════════════════════════


def test_aud10_11_01_encoded_slash_redaction_and_bounded_decoding():
    # 1. Encoded `/` credential paths must advance prev_segment context and redact secret payloads
    redacted_cases = (
        ("https://rpc.example.com/v3%2Fmysecretkey1234", "https://rpc.example.com/[REDACTED]"),
        ("https://rpc.example.com/v3%2fmysecretkey1234", "https://rpc.example.com/[REDACTED]"),
        ("https://rpc.example.com/v3%2F0123456789abcdef", "https://rpc.example.com/[REDACTED]"),
        (
            "https://rpc.example.com/v3%2F12345678-abcd-1234-abcd-1234567890ab",
            "https://rpc.example.com/[REDACTED]",
        ),
        ("https://rpc.example.com/secret%2Ftoken%2F12345678", "https://rpc.example.com/[REDACTED]"),
        ("https://rpc.example.com/api%2Dkey%2Fmysecret1", "https://rpc.example.com/[REDACTED]"),
        ("https://rpc.example.com/v3%252Fmysecretkey1234", "https://rpc.example.com/[REDACTED]"),
    )
    for raw_url, expected in redacted_cases:
        assert sanitize_rpc_url(raw_url) == expected, f"Failed encoded slash redaction for {raw_url}"

    # 2. Benign public URLs containing encoded `/` must be preserved without false positives
    for public_url in (
        "https://rpc.example.com/eth%2Fsepolia",
        "https://rpc.example.com/v3%2Fsepolia",
        "https://rpc.example.com/rpc%2Fmainnet",
    ):
        assert sanitize_rpc_url(public_url) == public_url

    # 3. Documented 2-pass bounded decoding boundary:
    # Double-encoded `%252D` decodes in 2 passes and is redacted, while triple-encoded
    # `%25252D` stops cleanly after 2 passes (DoS-bounded decoding) when not namespace-prefixed,
    # whereas namespace-prefixed triple-encoded children still redact.
    assert (
        sanitize_rpc_url("https://rpc.example.com/path/secret%252Dtoken%252D1234567890abcdef")
        == "https://rpc.example.com/path/[REDACTED]"
    )
    triple_encoded_no_ns = "https://rpc.example.com/path/secret%25252Dtoken%25252D1234567890abcdef"
    assert sanitize_rpc_url(triple_encoded_no_ns) == triple_encoded_no_ns
    assert (
        sanitize_rpc_url("https://rpc.example.com/v3/secret%25252Dtoken1234")
        == "https://rpc.example.com/v3/[REDACTED]"
    )


def test_aud10_11_02_scrub_rpc_secrets_redacted_query_idempotency():
    # 1. Mixed-case query secret URLs must NOT produce double closing brackets (`[REDACTED]]`)
    msg_1 = "Connection failed for https://rpc.example.org/sepolia?API_KEY=synthUpperSecret99&network=sepolia"
    scrubbed_1 = scrub_rpc_secrets(msg_1)
    assert scrubbed_1 == "Connection failed for https://rpc.example.org/sepolia?API_KEY=[REDACTED]&network=sepolia"
    assert "[REDACTED]]" not in scrubbed_1
    assert "synthUpperSecret99" not in scrubbed_1

    # 2. Standalone query fragment at end of URL without trailing params must preserve single `[REDACTED]`
    msg_2 = "GET https://rpc.example.org/sepolia?API_KEY=synthTailSecret88 failed"
    scrubbed_2 = scrub_rpc_secrets(msg_2)
    assert scrubbed_2 == "GET https://rpc.example.org/sepolia?API_KEY=[REDACTED] failed"
    assert "[REDACTED]]" not in scrubbed_2

    # 3. Bracket-wrapped URLs preserve ONLY the legitimate outer wrapper bracket around the inner redacted token
    msg_3 = "Error [https://rpc.example.org/v3/synthPathSecret77?API_KEY=synthQuerySecret66]"
    scrubbed_3 = scrub_rpc_secrets(msg_3)
    assert scrubbed_3 == "Error [https://rpc.example.org/v3/[REDACTED]?API_KEY=[REDACTED]]"
    assert "]]]" not in scrubbed_3

    # 4. Already-redacted strings and repeated calls are strictly idempotent
    already_redacted = "https://rpc.example.org/sepolia?API_KEY=[REDACTED]&network=sepolia"
    assert scrub_rpc_secrets(already_redacted) == already_redacted
    for sample in (msg_1, msg_2, msg_3, already_redacted, "auth error ?token=synthStandalone44&chain=11155111"):
        once = scrub_rpc_secrets(sample)
        twice = scrub_rpc_secrets(once)
        assert twice == once


@pytest.mark.asyncio
async def test_aud10_11_03_legacy_deal_chain_precedence_verify_and_sync(
    db_session: AsyncSession, client, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    buyer = User(
        email=f"aud101103-buyer-{uuid.uuid4().hex[:8]}@example.com",
        display_name="AUD101103 Buyer",
        primary_role=UserRole.BUYER,
        hashed_password="pw",
        wallet_address=BUYER_WALLET,
    )
    seller = User(
        email=f"aud101103-seller-{uuid.uuid4().hex[:8]}@example.com",
        display_name="AUD101103 Seller",
        primary_role=UserRole.SELLER,
        hashed_password="pw",
        wallet_address=SELLER_WALLET,
    )
    db_session.add_all([buyer, seller])
    await db_session.commit()
    await db_session.refresh(buyer)
    await db_session.refresh(seller)

    ANVIL_V2 = Web3.to_checksum_address("0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0")
    SEP_V2 = Web3.to_checksum_address("0x5555555555555555555555555555555555555555")
    SEP_V3 = Web3.to_checksum_address("0x6666666666666666666666666666666666666666")
    ANVIL_V3 = Web3.to_checksum_address("0x7777777777777777777777777777777777777777")
    ANVIL_RPC = "http://127.0.0.1:8545"
    SEPOLIA_RPC = "https://rpc.sepolia.example/v3/synth101103key"

    settings = get_settings()
    monkeypatch.setattr(settings, "anvil_web3_rpc_url", ANVIL_RPC)
    monkeypatch.setattr(settings, "sepolia_web3_rpc_url", SEPOLIA_RPC)
    monkeypatch.setattr(settings, "web3_rpc_url", ANVIL_RPC)
    monkeypatch.setattr(settings, "anvil_escrow_v2_contract_address", ANVIL_V2)
    monkeypatch.setattr(settings, "sepolia_escrow_v2_contract_address", SEP_V2)
    monkeypatch.setattr(settings, "escrow_v2_contract_address", None)
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", ANVIL_V3)
    monkeypatch.setattr(settings, "sepolia_escrow_v3_contract_address", SEP_V3)
    monkeypatch.setattr(settings, "escrow_v3_contract_address", None)
    monkeypatch.setattr(settings, "sepolia_treasury_address", Web3.to_checksum_address("0x1111111111111111111111111111111111111111"))
    monkeypatch.setattr(settings, "anvil_treasury_address", ANVIL_DEFAULT_TREASURY_ADDRESS)
    monkeypatch.setattr(settings, "sepolia_usdc_contract_address", "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238")
    monkeypatch.setattr(settings, "platform_fee_bps", 250)
    get_token_registry().refresh_registry()

    async def _seed_legacy_deal(
        *,
        deal_chain_id: int | None,
        offer_chain_id: int | None,
        contract_version: str | None = "v2",
        token_symbol: str = "ETH",
        contract_address: str | None = None,
        token_address: str | None = None,
        sign_consent: bool = True,
    ) -> EscrowDeal:
        req = Requirement(
            buyer_id=buyer.id,
            title="AUD-10.11-03 Legacy Chain Precedence",
            description="Test",
            category="compute",
            currency=token_symbol,
            token_address=token_address or ETH_SENTINEL_ADDRESS,
            token_decimals=18 if token_symbol == "ETH" else 6,
        )
        db_session.add(req)
        await db_session.commit()
        await db_session.refresh(req)

        dec = 18 if token_symbol == "ETH" else 6
        base_units_str = str(10**dec)
        offer = Offer(
            requirement_id=req.id,
            seller_id=seller.id,
            price_eth=Decimal("1.0"),
            currency=token_symbol,
            token_address=token_address or ETH_SENTINEL_ADDRESS,
            token_decimals=dec,
            price_base_units=base_units_str,
            delivery_deadline=int(time.time()) + 86400,
            terms="AUD-10.11-03 test terms",
            status=OfferStatus.ACCEPTED,
            chain_id=offer_chain_id,
        )
        db_session.add(offer)
        await db_session.commit()
        await db_session.refresh(offer)

        _, ag_hash = agreement_service.generate_canonical_hash_for_entities(offer, req)
        deal = EscrowDeal(
            offer_id=offer.id,
            buyer_id=buyer.id,
            seller_id=seller.id,
            amount_eth=Decimal("1.0"),
            amount_base_units=base_units_str,
            token_symbol=token_symbol,
            token_decimals=dec,
            token_address=token_address,
            contract_address=contract_address,
            on_chain_state=None,
            deadline_ts=offer.delivery_deadline,
            chain_id=deal_chain_id,
            contract_version=contract_version,
            agreement_hash=ag_hash,
            agreement_version=1,
        )
        db_session.add(deal)
        await db_session.commit()
        await db_session.refresh(deal)
        if sign_consent:
            for u, pk in ((buyer, BUYER_PK), (seller, SELLER_PK)):
                ch = await consent_service.create_consent_challenge(db_session, u, deal.offer_id, deal_id=deal.id)
                signable = encode_typed_data(
                    domain_data=ch.domain,
                    message_types={"AgreementConsent": ch.types["AgreementConsent"]},
                    message_data=ch.message,
                )
                sig = Account.sign_message(signable, private_key=pk).signature.hex()
                await consent_service.verify_and_record_consent(
                    db_session, u, deal.offer_id, ch.nonce, sig, deal_id=deal.id
                )
        return deal

    def _build_v2_mocks(
        deal: EscrowDeal,
        *,
        expected_chain_id: int,
        expected_contract: str,
        chain_deal_id: int,
    ):
        mock_rpc = MagicMock()
        mock_rpc.is_connected.return_value = True
        mock_rpc.eth.chain_id = expected_chain_id
        tx_hash = "0x" + f"{chain_deal_id:02x}" * 32
        mock_rpc.eth.get_transaction.return_value = {
            "blockNumber": 123,
            "chainId": expected_chain_id,
            "to": expected_contract,
            "from": BUYER_WALLET,
            "value": 10**18,
        }
        mock_rpc.eth.get_transaction_receipt.return_value = {
            "blockNumber": 123,
            "status": 1,
            "to": expected_contract,
            "logs": [],
        }

        uuid_hash = Web3.keccak(text=str(deal.id))
        ag_hash_bytes = bytes.fromhex(deal.agreement_hash[2:])
        mock_v2 = MagicMock()
        mock_v2.events.DealFunded.return_value.process_receipt.return_value = [
            {
                "address": expected_contract,
                "args": {
                    "chainDealId": chain_deal_id,
                    "dealUuid": str(deal.id),
                    "dealUuidHash": uuid_hash,
                    "buyer": BUYER_WALLET,
                    "seller": SELLER_WALLET,
                    "amount": 10**18,
                    "deliveryDeadline": deal.deadline_ts,
                    "agreementHash": ag_hash_bytes,
                },
            }
        ]
        mock_v2.functions.getDeal.return_value.call.side_effect = [
            (
                BUYER_WALLET,
                SELLER_WALLET,
                10**18,
                deal.deadline_ts,
                ag_hash_bytes,
                uuid_hash,
                0,  # State.FUNDED (checked during verify_funding_transaction)
                False,
            ),
            (
                BUYER_WALLET,
                SELLER_WALLET,
                10**18,
                deal.deadline_ts,
                ag_hash_bytes,
                uuid_hash,
                2,  # State.RELEASED (checked during sync_deal_state)
                True,
            ),
        ]
        return mock_rpc, mock_v2, tx_hash

    async def _assert_verify_and_sync_routes_to(
        deal_id: uuid.UUID,
        *,
        expected_chain_id: int,
        expected_rpc: str,
        expected_contract: str,
        chain_deal_id: int,
    ):
        # Load EscrowDeal WITHOUT selectinload(EscrowDeal.offer) to verify service loader handles unloaded offer safely.
        fresh_deal = (
            await db_session.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))
        ).scalar_one()
        mock_rpc, mock_v2, tx_hash = _build_v2_mocks(
            fresh_deal,
            expected_chain_id=expected_chain_id,
            expected_contract=expected_contract,
            chain_deal_id=chain_deal_id,
        )

        # Historical deal.chain_id must NOT be silently mutated by verification/sync
        expected_initial_deal_chain_id = fresh_deal.chain_id
        with patch("app.services.escrow_service.get_web3", return_value=mock_rpc) as mock_gw3, patch(
            "app.services.escrow_service.get_escrow_v2_contract", return_value=mock_v2
        ) as mock_get_v2:
            verified = await escrow_service.verify_funding_transaction(db_session, fresh_deal, tx_hash, buyer)
            assert verified.chain_id == expected_initial_deal_chain_id
            assert verified.contract_version == "v2"
            assert verified.contract_address == expected_contract
            assert verified.chain_deal_id == chain_deal_id
            assert (mock_gw3.call_args.kwargs.get("rpc_url") or settings.web3_rpc_url) == expected_rpc
            mock_get_v2.assert_called_once_with(mock_rpc, chain_id=expected_chain_id)

        with patch("app.services.escrow_service.get_web3", return_value=mock_rpc) as mock_gw3_sync, patch(
            "app.services.escrow_service.get_escrow_v2_contract", return_value=mock_v2
        ) as mock_get_v2_sync:
            synced = await escrow_service.sync_deal_state(db_session, deal_id, buyer)
            assert synced.on_chain_state == EscrowState.RELEASED
            assert synced.chain_id == expected_initial_deal_chain_id
            assert (mock_gw3_sync.call_args.kwargs.get("rpc_url") or settings.web3_rpc_url) == expected_rpc
            mock_get_v2_sync.assert_called_once_with(mock_rpc, chain_id=expected_chain_id)

    # Case A: deal.chain_id=None, offer.chain_id=Sepolia, settings.chain_id=Anvil -> Sepolia wins (non-mutating resolution + full verify/sync)
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    deal_a_unversioned = await _seed_legacy_deal(
        deal_chain_id=None, offer_chain_id=CHAIN_ID_SEPOLIA, contract_version=None, sign_consent=False
    )
    deal_a_unversioned_loaded = (
        await db_session.execute(
            select(EscrowDeal)
            .where(EscrowDeal.id == deal_a_unversioned.id)
            .options(selectinload(EscrowDeal.offer))
        )
    ).scalar_one()
    assert escrow_service._resolve_deal_chain_id(deal_a_unversioned_loaded, settings) == CHAIN_ID_SEPOLIA
    assert deal_a_unversioned_loaded.chain_id is None

    deal_a = await _seed_legacy_deal(deal_chain_id=None, offer_chain_id=CHAIN_ID_SEPOLIA, contract_version="v2")
    deal_a_loaded = (
        await db_session.execute(
            select(EscrowDeal).where(EscrowDeal.id == deal_a.id).options(selectinload(EscrowDeal.offer))
        )
    ).scalar_one()
    assert escrow_service._resolve_deal_chain_id(deal_a_loaded, settings) == CHAIN_ID_SEPOLIA
    assert deal_a_loaded.chain_id is None  # Read-only helper must not mutate persisted DB row
    assert deal_a_loaded.offer.chain_id == CHAIN_ID_SEPOLIA
    await _assert_verify_and_sync_routes_to(
        deal_a.id,
        expected_chain_id=CHAIN_ID_SEPOLIA,
        expected_rpc=SEPOLIA_RPC,
        expected_contract=SEP_V2,
        chain_deal_id=101,
    )

    # Also exercise HTTP POST /verify-funding with deal.chain_id=None and offer.chain_id=Sepolia (endpoint eager-load)
    deal_a_http = await _seed_legacy_deal(deal_chain_id=None, offer_chain_id=CHAIN_ID_SEPOLIA, contract_version="v2")
    mock_http_rpc, mock_http_v2, tx_http = _build_v2_mocks(
        deal_a_http,
        expected_chain_id=CHAIN_ID_SEPOLIA,
        expected_contract=SEP_V2,
        chain_deal_id=102,
    )
    buyer_jwt = create_access_token(str(buyer.id), {"role": "buyer"})
    with patch("app.services.escrow_service.get_web3", return_value=mock_http_rpc) as mock_gw3_http, patch(
        "app.services.escrow_service.get_escrow_v2_contract", return_value=mock_http_v2
    ):
        resp = await client.post(
            f"/api/v1/escrow/deals/{deal_a_http.id}/verify-funding",
            json={"tx_hash": tx_http},
            headers={"Authorization": f"Bearer {buyer_jwt}"},
        )
    assert resp.status_code == 200
    assert resp.json()["chain_id"] is None
    assert resp.json()["contract_address"] == SEP_V2
    assert mock_gw3_http.call_args.kwargs.get("rpc_url") == SEPOLIA_RPC

    # Case B: deal.chain_id=None, offer.chain_id=Anvil, settings.chain_id=Sepolia -> Anvil wins
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_SEPOLIA)
    deal_b = await _seed_legacy_deal(deal_chain_id=None, offer_chain_id=CHAIN_ID_ANVIL, contract_version="v2")
    deal_b_loaded = (
        await db_session.execute(
            select(EscrowDeal).where(EscrowDeal.id == deal_b.id).options(selectinload(EscrowDeal.offer))
        )
    ).scalar_one()
    assert escrow_service._resolve_deal_chain_id(deal_b_loaded, settings) == CHAIN_ID_ANVIL
    await _assert_verify_and_sync_routes_to(
        deal_b.id,
        expected_chain_id=CHAIN_ID_ANVIL,
        expected_rpc=ANVIL_RPC,
        expected_contract=ANVIL_V2,
        chain_deal_id=103,
    )

    # Case C: Explicit deal.chain_id=Anvil overrides offer.chain_id=Sepolia
    deal_c = await _seed_legacy_deal(deal_chain_id=CHAIN_ID_ANVIL, offer_chain_id=CHAIN_ID_SEPOLIA)
    await _assert_verify_and_sync_routes_to(
        deal_c.id,
        expected_chain_id=CHAIN_ID_ANVIL,
        expected_rpc=ANVIL_RPC,
        expected_contract=ANVIL_V2,
        chain_deal_id=104,
    )

    # Case D: Explicit deal.chain_id=Sepolia overrides offer.chain_id=Anvil
    deal_d = await _seed_legacy_deal(deal_chain_id=CHAIN_ID_SEPOLIA, offer_chain_id=CHAIN_ID_ANVIL)
    await _assert_verify_and_sync_routes_to(
        deal_d.id,
        expected_chain_id=CHAIN_ID_SEPOLIA,
        expected_rpc=SEPOLIA_RPC,
        expected_contract=SEP_V2,
        chain_deal_id=105,
    )

    # Case E: Both deal.chain_id=None and offer.chain_id=None -> falls back cleanly to settings.chain_id
    monkeypatch.setattr(settings, "chain_id", CHAIN_ID_ANVIL)
    deal_e = await _seed_legacy_deal(deal_chain_id=None, offer_chain_id=None, sign_consent=False)
    deal_e_loaded = (
        await db_session.execute(
            select(EscrowDeal).where(EscrowDeal.id == deal_e.id).options(selectinload(EscrowDeal.offer))
        )
    ).scalar_one()
    assert escrow_service._resolve_deal_chain_id(deal_e_loaded, settings) == CHAIN_ID_ANVIL
    assert deal_e_loaded.chain_id is None

    # Case F: Unsupported offer.chain_id when deal.chain_id=None rejects with UnsupportedChainError across resolve, verify, and sync
    deal_f = await _seed_legacy_deal(deal_chain_id=None, offer_chain_id=999999, sign_consent=False)
    deal_f.chain_deal_id = 106
    await db_session.commit()
    deal_f_loaded = (
        await db_session.execute(
            select(EscrowDeal).where(EscrowDeal.id == deal_f.id).options(selectinload(EscrowDeal.offer))
        )
    ).scalar_one()
    with pytest.raises(UnsupportedChainError, match="999999"):
        escrow_service._resolve_deal_chain_id(deal_f_loaded, settings)
    with pytest.raises(UnsupportedChainError, match="999999"):
        await escrow_service.verify_funding_transaction(db_session, deal_f, "0x" + "fa" * 32, buyer)
    with pytest.raises(UnsupportedChainError, match="999999"):
        await escrow_service.sync_deal_state(db_session, deal_f.id, buyer)

    # Case G: Strict V3 fail-closed invariants remain intact (offer.chain_id NEVER satisfies missing deal.chain_id on V3)
    v3_sep_offer = await _seed_legacy_deal(
        deal_chain_id=None,
        offer_chain_id=CHAIN_ID_SEPOLIA,
        contract_version="v3",
        token_symbol="USDC",
        contract_address=None,
        token_address="0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
        sign_consent=False,
    )
    v3_sep_offer.chain_deal_id = 107
    await db_session.commit()
    v3_loaded = (
        await db_session.execute(
            select(EscrowDeal).where(EscrowDeal.id == v3_sep_offer.id).options(selectinload(EscrowDeal.offer))
        )
    ).scalar_one()
    for active_cfg_chain in (CHAIN_ID_SEPOLIA, CHAIN_ID_ANVIL):
        monkeypatch.setattr(settings, "chain_id", active_cfg_chain)
        with pytest.raises(ValueError, match="missing chain_id"):
            escrow_service._resolve_deal_chain_id(v3_loaded, settings)
        with pytest.raises(ValueError, match="missing chain_id"):
            await escrow_service.verify_funding_transaction(db_session, v3_loaded, "0x" + "fb" * 32, buyer)
        with pytest.raises(ValueError, match="missing chain_id"):
            await escrow_service.sync_deal_state(db_session, v3_sep_offer.id, buyer)

