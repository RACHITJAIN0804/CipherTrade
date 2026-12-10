"""
Phase 6.2.2.3.10.21 Backend V3 API Remediation Tests:
- AUD-10.20-03: Preserve all nine V3 fields in EscrowTransactionRead & endpoints without float conversion.
- AUD-10.20-04: Exact base-10 JSON decimal-string serialization for EIP-712 uint256 amounts.
- AUD-10.20-05: Chain-scoped GET /api/v1/escrow/tokens endpoint backed by TokenRegistry.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import Web3

from app.api.v1.endpoints.escrow import format_escrow_transaction
from app.config import Settings, get_settings
from app.core import token_registry as token_registry_module
from app.core.blockchain import (
    ANVIL_DEFAULT_TREASURY_ADDRESS,
    ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
    ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
    ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
)
from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX
from app.core.token_conversion import BaseUnitStr, JS_MAX_SAFE_INTEGER, to_exact_uint256_str
from app.core.token_registry import (
    CHAIN_ID_ANVIL,
    CHAIN_ID_SEPOLIA,
    ETH_SENTINEL_ADDRESS,
    SEPOLIA_USDC_OFFICIAL,
    TokenConfigurationError,
    TokenMetadata,
    TokenRegistry,
    TokenType,
    TrustLevel,
)
from app.models.models import (
    AgreementAmendment,
    EscrowDeal,
    EscrowState,
    Offer,
    OfferStatus,
    Requirement,
    User,
    UserRole,
)
from app.schemas.consent import (
    CommercialAgreementPayload,
    CommercialAgreementV3Payload,
    ConsentChallengeResponse,
    DeadlineExtensionChallengeResponse,
    PartyConsentProofPayload,
)
from app.schemas.escrow import (
    EscrowDealCreate,
    EscrowDealRead,
    EscrowTokenListResponse,
    EscrowTokenRead,
)
from app.services import agreement_service, consent_service


BUYER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
BUYER_WALLET = Web3.to_checksum_address("0x70997970C51812dc3A010C7d01b50e0d17dc79C8")
SELLER_PK = "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"
SELLER_WALLET = Web3.to_checksum_address("0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC")

ANVIL_USDC = Web3.to_checksum_address("0xCf7Ed3AccA5a467e9e704C703E8D87F634fB0Fc9")
ANVIL_USDT = Web3.to_checksum_address("0xDc64a140Aa3E981100a9becA4E685f962f0cF6C9")
SEPOLIA_V3 = Web3.to_checksum_address("0x0165878A594ca255338adfa4d48449f69242Eb8F")
SEPOLIA_USDT = Web3.to_checksum_address("0xa513E6E4b8f2a923D98304ec87F64353C4D5C853")
SEPOLIA_TREASURY = Web3.to_checksum_address("0x7777777777777777777777777777777777777777")


async def _register_and_login(
    client: AsyncClient,
    db: AsyncSession,
    *,
    email: str,
    role: UserRole,
    wallet_address: str | None = None,
) -> tuple[str, User]:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "display_name": f"User {email}",
            "primary_role": role.value,
            "password": "ValidPassword1!",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "ValidPassword1!"},
    )
    token = login.json()["access_token"]

    from sqlalchemy import select

    user = (await db.execute(select(User).where(User.email == email))).scalar_one()
    if wallet_address is not None:
        user.wallet_address = Web3.to_checksum_address(wallet_address)
        await db.commit()
        await db.refresh(user)
    return token, user


def _verified_registry_settings(
    *,
    chain_id: int = CHAIN_ID_ANVIL,
    sepolia_v3: str | None = SEPOLIA_V3,
    sepolia_treasury: str | None = SEPOLIA_TREASURY,
) -> Settings:
    return Settings(
        chain_id=chain_id,
        web3_rpc_url="http://127.0.0.1:8545",
        escrow_contract_address=ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        escrow_v2_contract_address=ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
        escrow_v3_contract_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        anvil_escrow_v3_contract_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        anvil_usdc_contract_address=ANVIL_USDC,
        anvil_usdt_contract_address=ANVIL_USDT,
        treasury_address=ANVIL_DEFAULT_TREASURY_ADDRESS,
        sepolia_escrow_v3_contract_address=sepolia_v3,
        sepolia_usdc_contract_address=SEPOLIA_USDC_OFFICIAL,
        sepolia_usdt_contract_address=SEPOLIA_USDT,
        sepolia_treasury_address=sepolia_treasury,
        platform_fee_bps=250,
    )


def _mark_verified(registry: TokenRegistry, chain_id: int, symbol: str) -> TokenMetadata:
    meta = registry.get_token(chain_id, symbol)
    verified = meta.with_verification(
        trust_level=TrustLevel.VERIFIED,
        is_funding_permitted=bool(meta.is_enabled and meta.operator_funding_permitted),
        on_chain_allowed=True,
    )
    registry._tokens[(chain_id, verified.symbol)] = verified
    return verified


def _sign_typed_data_json(typed_data: dict, private_key: str) -> str:
    signable = encode_typed_data(full_message=typed_data)
    sig = Account.from_key(private_key).sign_message(signable).signature.hex()
    return sig if sig.startswith("0x") else f"0x{sig}"


# ─────────────────────────────────────────────────────────────────────────────
# 1. AUD-10.20-03: Preserve V3 Fields in EscrowTransactionRead Endpoints
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec",
    [
        {
            "symbol": "ETH",
            "token_address": ETH_SENTINEL_ADDRESS,
            "decimals": 18,
            "chain_id": CHAIN_ID_ANVIL,
            "contract_address": ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
            "treasury_address": ANVIL_DEFAULT_TREASURY_ADDRESS,
            # Fine low-order digits that IEEE-754 float64 corrupts if converted!
            "amount_eth": Decimal("1.512345678901234567"),
            "amount_base_units": "1512345678901234567",
            "fee_bps": 250,
            "agreement_version": 2,
            "prev_hash": "0x" + "ab" * 32,
        },
        {
            "symbol": "USDC",
            "token_address": SEPOLIA_USDC_OFFICIAL,
            "decimals": 6,
            "chain_id": CHAIN_ID_SEPOLIA,
            "contract_address": SEPOLIA_V3,
            "treasury_address": SEPOLIA_TREASURY,
            # Large 6-decimal amount > JS MAX_SAFE_INTEGER
            "amount_eth": Decimal("10000000000.123456"),
            "amount_base_units": "10000000000123456",
            "fee_bps": 150,
            "agreement_version": 3,
            "prev_hash": "0x" + "cd" * 32,
        },
        {
            "symbol": "USDT",
            "token_address": ANVIL_USDT,
            "decimals": 6,
            "chain_id": CHAIN_ID_ANVIL,
            "contract_address": ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
            "treasury_address": ANVIL_DEFAULT_TREASURY_ADDRESS,
            "amount_eth": Decimal("2500.654321"),
            "amount_base_units": "2500654321",
            "fee_bps": 300,
            "agreement_version": 1,
            "prev_hash": None,
        },
    ],
)
async def test_v3_fields_preserved_across_all_transaction_endpoints(
    client: AsyncClient,
    db_session: AsyncSession,
    spec: dict,
):
    buyer_token, buyer = await _register_and_login(
        client, db_session,
        email=f"b_{spec['symbol'].lower()}_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
        wallet_address=BUYER_WALLET,
    )
    seller_token, seller = await _register_and_login(
        client, db_session,
        email=f"s_{spec['symbol'].lower()}_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.SELLER,
        wallet_address=SELLER_WALLET,
    )
    intruder_token, _ = await _register_and_login(
        client, db_session,
        email=f"i_{spec['symbol'].lower()}_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
    )

    req = Requirement(
        buyer_id=buyer.id,
        title=f"{spec['symbol']} Requirement",
        description="End-to-end V3 transaction serialization audit test.",
        category="security",
        currency=spec["symbol"],
        token_address=spec["token_address"],
        token_decimals=spec["decimals"],
        chain_id=spec["chain_id"],
    )
    db_session.add(req)
    await db_session.flush()

    deadline_ts = int(time.time()) + 86400
    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=spec["amount_eth"],
        currency=spec["symbol"],
        token_address=spec["token_address"],
        token_decimals=spec["decimals"],
        chain_id=spec["chain_id"],
        price_base_units=spec["amount_base_units"],
        delivery_deadline=deadline_ts,
        terms="Strict V3 escrow delivery specification.",
        status=OfferStatus.ACCEPTED,
    )
    db_session.add(offer)
    await db_session.flush()

    deal_id = uuid.uuid4()
    ag_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal_id),
        agreement_version=spec["agreement_version"],
        previous_agreement_hash=spec["prev_hash"] or ("0x" + "0" * 64),
        offer_id=str(offer.id),
        buyer_address=BUYER_WALLET,
        seller_address=SELLER_WALLET,
        token_address=spec["token_address"],
        amount_base_units=int(spec["amount_base_units"]),
        fee_bps=spec["fee_bps"],
        treasury_address=spec["treasury_address"],
        delivery_deadline=deadline_ts,
    )

    deal = EscrowDeal(
        id=deal_id,
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        chain_deal_id=42,
        fund_tx_hash="0x" + "77" * 32,
        contract_address=spec["contract_address"],
        contract_version="v3",
        amount_eth=spec["amount_eth"],
        chain_id=spec["chain_id"],
        token_address=spec["token_address"],
        token_symbol=spec["symbol"],
        token_decimals=spec["decimals"],
        amount_base_units=spec["amount_base_units"],
        fee_bps=spec["fee_bps"],
        treasury_address=spec["treasury_address"],
        agreement_version=spec["agreement_version"],
        previous_agreement_hash=spec["prev_hash"],
        deadline_ts=deadline_ts,
        agreement_hash=ag_hash,
        on_chain_state=EscrowState.FUNDED,
    )
    db_session.add(deal)
    await db_session.commit()

    def _assert_all_nine_fields(payload: dict) -> None:
        assert payload["chain_id"] == spec["chain_id"]
        assert payload["token_address"] == spec["token_address"]
        assert payload["token_symbol"] == spec["symbol"]
        assert payload["token_decimals"] == spec["decimals"]
        assert isinstance(payload["amount_base_units"], str)
        assert payload["amount_base_units"] == spec["amount_base_units"]
        assert payload["fee_bps"] == spec["fee_bps"]
        assert payload["treasury_address"] == spec["treasury_address"]
        assert payload["agreement_version"] == spec["agreement_version"]
        assert payload["previous_agreement_hash"] == spec["prev_hash"]
        assert payload["contract_version"] == "v3"
        assert payload["contract_address"] == spec["contract_address"]

    # 1. Buyer list
    buyer_list = await client.get(
        "/api/v1/escrow/deals/buyer",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert buyer_list.status_code == 200
    assert buyer_list.json()["total"] == 1
    _assert_all_nine_fields(buyer_list.json()["items"][0])

    # 2. Seller list
    seller_list = await client.get(
        "/api/v1/escrow/deals/seller",
        headers={"Authorization": f"Bearer {seller_token}"},
    )
    assert seller_list.status_code == 200
    assert seller_list.json()["total"] == 1
    _assert_all_nine_fields(seller_list.json()["items"][0])

    # 3. Transaction detail
    detail_resp = await client.get(
        f"/api/v1/escrow/{deal.id}",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert detail_resp.status_code == 200
    _assert_all_nine_fields(detail_resp.json())

    # 4. Sync endpoint (mock RPC sync returning updated DB deal)
    with patch(
        "app.services.escrow_service.sync_deal_state",
        return_value=deal,
    ):
        sync_resp = await client.post(
            f"/api/v1/escrow/deals/{deal.id}/sync",
            headers={"Authorization": f"Bearer {seller_token}"},
        )
    assert sync_resp.status_code == 200
    _assert_all_nine_fields(sync_resp.json())

    # 5. Unauthorized isolation checks
    intruder_detail = await client.get(
        f"/api/v1/escrow/{deal.id}",
        headers={"Authorization": f"Bearer {intruder_token}"},
    )
    assert intruder_detail.status_code == 403
    intruder_list = await client.get(
        "/api/v1/escrow/deals/buyer",
        headers={"Authorization": f"Bearer {intruder_token}"},
    )
    assert intruder_list.status_code == 200
    assert intruder_list.json()["total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_version,contract_addr", [
    ("v1", ANVIL_DEFAULT_V1_CONTRACT_ADDRESS),
    ("v2", ANVIL_DEFAULT_V2_CONTRACT_ADDRESS),
])
async def test_legacy_v1_v2_serialization_preserves_nulls_and_no_v3_defaults(
    client: AsyncClient,
    db_session: AsyncSession,
    legacy_version: str,
    contract_addr: str,
):
    buyer_token, buyer = await _register_and_login(
        client, db_session,
        email=f"b_{legacy_version}_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
        wallet_address=BUYER_WALLET,
    )
    _, seller = await _register_and_login(
        client, db_session,
        email=f"s_{legacy_version}_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.SELLER,
        wallet_address=SELLER_WALLET,
    )

    req = Requirement(
        buyer_id=buyer.id,
        title=f"Legacy {legacy_version.upper()} Requirement",
        description="Legacy serialization non-regression check.",
        category="software",
    )
    db_session.add(req)
    await db_session.flush()

    deadline_ts = int(time.time()) + 86400
    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=Decimal("2.0"),
        delivery_deadline=deadline_ts,
        terms="Standard legacy terms.",
        status=OfferStatus.ACCEPTED,
    )
    db_session.add(offer)
    await db_session.flush()

    deal = EscrowDeal(
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        chain_deal_id=7,
        fund_tx_hash="0x" + ("11" if legacy_version == "v1" else "22") * 32,
        contract_address=contract_addr,
        contract_version=legacy_version,
        amount_eth=Decimal("2.0"),
        amount_base_units="2000000000000000000",
        chain_id=None,
        token_address=None,
        fee_bps=None,
        treasury_address=None,
        previous_agreement_hash=None,
        deadline_ts=deadline_ts,
        agreement_hash="0x" + "99" * 32,
        on_chain_state=EscrowState.FUNDED,
    )
    db_session.add(deal)
    await db_session.commit()

    detail = await client.get(
        f"/api/v1/escrow/{deal.id}",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert detail.status_code == 200
    data = detail.json()
    assert data["contract_version"] == legacy_version
    assert data["contract_address"] == contract_addr
    assert data["chain_id"] is None
    assert data["token_address"] is None
    assert data["fee_bps"] is None
    assert data["treasury_address"] is None
    assert data["previous_agreement_hash"] is None
    assert data["token_symbol"] == "ETH"
    assert data["token_decimals"] == 18
    assert data["agreement_version"] == 1
    assert data["amount_base_units"] == "2000000000000000000"


def test_format_escrow_transaction_handles_nullable_legacy_fields_and_rejects_float_base_units():
    now = datetime.now(timezone.utc)
    legacy_mock = SimpleNamespace(
        id=uuid.uuid4(),
        offer_id=uuid.uuid4(),
        buyer_id=uuid.uuid4(),
        seller_id=uuid.uuid4(),
        chain_deal_id=None,
        fund_tx_hash=None,
        amount_eth=Decimal("1.25"),
        chain_id=None,
        token_address=None,
        token_symbol=None,
        token_decimals=None,
        amount_base_units=None,
        fee_bps=None,
        treasury_address=None,
        agreement_version=None,
        previous_agreement_hash=None,
        deadline_ts=1800000000,
        agreement_hash=None,
        on_chain_state=None,
        contract_address=ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        contract_version="v1",
        created_at=now,
        updated_at=now,
        offer=None,
        buyer=None,
        seller=None,
    )
    formatted = format_escrow_transaction(legacy_mock)
    assert formatted.chain_id is None
    assert formatted.token_address is None
    assert formatted.token_symbol is None
    assert formatted.token_decimals is None
    assert formatted.amount_base_units is None
    assert formatted.fee_bps is None
    assert formatted.treasury_address is None
    assert formatted.agreement_version is None
    assert formatted.previous_agreement_hash is None

    # Float amount_base_units must fail closed rather than silently converting via float
    legacy_mock.amount_base_units = 1.5e18
    with pytest.raises((ValueError, TypeError)):
        format_escrow_transaction(legacy_mock)

    with pytest.raises(ValidationError):
        EscrowDealRead(
            id=uuid.uuid4(),
            offer_id=uuid.uuid4(),
            buyer_id=uuid.uuid4(),
            seller_id=uuid.uuid4(),
            chain_deal_id=None,
            fund_tx_hash=None,
            amount_eth=1.5,
            amount_base_units=1.5e18,  # type: ignore[arg-type]
            deadline_ts=1800000000,
            agreement_hash=None,
            on_chain_state=None,
            created_at=now,
            updated_at=now,
        )


# ─────────────────────────────────────────────────────────────────────────────
# 2. AUD-10.20-04: EIP-712 Amount Precision & Exact JSON Serialization
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw_input,expected_str",
    [
        (0, "0"),
        ("0", "0"),
        (1000000, "1000000"),
        (JS_MAX_SAFE_INTEGER, str(JS_MAX_SAFE_INTEGER)),
        (JS_MAX_SAFE_INTEGER + 1, str(JS_MAX_SAFE_INTEGER + 1)),
        ("1512345678901234567", "1512345678901234567"),
        ("95000000000000000", "95000000000000000"),  # Large USDC base units > 2^53 - 1
        ("95000000000000001", "95000000000000001"),  # Large USDT base units > 2^53 - 1
        (UINT256_MAX, str(UINT256_MAX)),
    ],
)
def test_eip712_uint256_exact_json_string_boundaries(raw_input, expected_str: str):
    wrapped = to_exact_uint256_str(raw_input)
    assert isinstance(wrapped, str)
    assert wrapped == expected_str
    assert int(wrapped) == int(expected_str)
    assert "e" not in wrapped.lower()

    resp = ConsentChallengeResponse(
        domain={"name": "CipherTrade", "version": "3", "chainId": 31337},
        types={"AgreementConsent": [{"name": "amount", "type": "uint256"}]},
        message={"amount": raw_input, "deadline": 1800000000},
        nonce="a" * 64,
        deadline=1800000000,
    )
    raw_json = resp.model_dump_json()
    parsed = json.loads(raw_json)
    assert isinstance(parsed["message"]["amount"], str)
    assert parsed["message"]["amount"] == expected_str
    assert "e" not in parsed["message"]["amount"].lower()
    # Small safe deadline integer stays int
    assert type(parsed["message"]["deadline"]) is int


@pytest.mark.parametrize(
    "bad_val",
    [
        -1,
        "-1",
        "1.5",
        1.5,
        True,
        False,
        "1e18",
        "1E6",
        "01",
        "",
        "abc",
        " 100 ",
        UINT256_MAX + 1,
        str(UINT256_MAX + 1),
    ],
)
def test_eip712_uint256_rejects_malformed_negative_float_and_overflow(bad_val):
    with pytest.raises((ValueError, TypeError)):
        to_exact_uint256_str(bad_val)

    with pytest.raises(ValidationError):
        ConsentChallengeResponse(
            domain={"name": "CipherTrade", "version": "3", "chainId": 31337},
            types={"AgreementConsent": [{"name": "amount", "type": "uint256"}]},
            message={"amount": bad_val, "deadline": 1800000000},
            nonce="a" * 64,
            deadline=1800000000,
        )

    with pytest.raises(ValidationError):
        CommercialAgreementPayload(
            agreementHash="0x" + "1" * 64,
            offerId=str(uuid.uuid4()),
            dealId=str(uuid.uuid4()),
            buyer=BUYER_WALLET,
            seller=SELLER_WALLET,
            amount=bad_val,  # type: ignore[arg-type]
            deliveryDeadline=1800000000,
        )

    with pytest.raises(ValidationError):
        CommercialAgreementV3Payload(
            agreementHash="0x" + "1" * 64,
            previousAgreementHash="0x" + "0" * 64,
            agreementVersion=1,
            offerId=str(uuid.uuid4()),
            dealId=str(uuid.uuid4()),
            buyer=BUYER_WALLET,
            seller=SELLER_WALLET,
            token=ETH_SENTINEL_ADDRESS,
            amount=bad_val,  # type: ignore[arg-type]
            feeBps=250,
            treasury=ANVIL_DEFAULT_TREASURY_ADDRESS,
            deliveryDeadline=1800000000,
        )


def test_deadline_extension_response_protects_unsafe_uint256_boundaries():
    unsafe = JS_MAX_SAFE_INTEGER + 5
    ok_resp = DeadlineExtensionChallengeResponse(
        domain={"name": "CipherTrade", "version": "3", "chainId": 31337},
        types={"DeadlineExtension": [{"name": "chainDealId", "type": "uint256"}]},
        message={
            "chainDealId": 7,
            "currentDeadline": 1800000000,
            "newDeadline": unsafe,
            "deadline": 1800000600,
        },
        nonce="b" * 64,
        deadline=1800000600,
    )
    parsed = json.loads(ok_resp.model_dump_json())
    assert type(parsed["message"]["chainDealId"]) is int
    assert parsed["message"]["chainDealId"] == 7
    assert isinstance(parsed["message"]["newDeadline"], str)
    assert parsed["message"]["newDeadline"] == str(unsafe)

    with pytest.raises(ValidationError):
        DeadlineExtensionChallengeResponse(
            domain={"name": "CipherTrade", "version": "3", "chainId": 31337},
            types={"DeadlineExtension": []},
            message={"chainDealId": -1},
            nonce="b" * 64,
            deadline=1800000600,
        )


@pytest.mark.asyncio
async def test_v3_initial_and_amendment_challenges_json_string_precision_and_verify_roundtrip(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    monkeypatch.setattr("app.services.consent_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)

    reg = TokenRegistry(settings=settings)
    _mark_verified(reg, CHAIN_ID_ANVIL, "ETH")
    monkeypatch.setattr("app.services.consent_service.get_token_registry", lambda: reg)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg)

    buyer_token, buyer = await _register_and_login(
        client, db_session,
        email=f"b_eip712_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
        wallet_address=BUYER_WALLET,
    )
    seller_token, seller = await _register_and_login(
        client, db_session,
        email=f"s_eip712_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.SELLER,
        wallet_address=SELLER_WALLET,
    )

    # Fine wei amount that corrupts in JS Number / float64 (> 9007199254740991)
    exact_wei_str = "1512345678901234567"
    exact_eth_dec = Decimal("1.512345678901234567")
    deadline_ts = int(time.time()) + 86400

    req = Requirement(
        buyer_id=buyer.id,
        title="Precision EIP-712 Audit Deal",
        description="Verify HTTP JSON transport keeps exact uint256 string.",
        category="security",
        currency="ETH",
        token_address=ETH_SENTINEL_ADDRESS,
        token_decimals=18,
        chain_id=CHAIN_ID_ANVIL,
    )
    db_session.add(req)
    await db_session.flush()

    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=exact_eth_dec,
        currency="ETH",
        token_address=ETH_SENTINEL_ADDRESS,
        token_decimals=18,
        chain_id=CHAIN_ID_ANVIL,
        price_base_units=exact_wei_str,
        delivery_deadline=deadline_ts,
        terms="Exact 18-decimal wei transfer terms.",
        status=OfferStatus.ACCEPTED,
    )
    db_session.add(offer)
    await db_session.flush()

    deal_id = uuid.uuid4()
    ag_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal_id),
        agreement_version=1,
        previous_agreement_hash="0x" + "0" * 64,
        offer_id=str(offer.id),
        buyer_address=BUYER_WALLET,
        seller_address=SELLER_WALLET,
        token_address=ETH_SENTINEL_ADDRESS,
        amount_base_units=int(exact_wei_str),
        fee_bps=250,
        treasury_address=ANVIL_DEFAULT_TREASURY_ADDRESS,
        delivery_deadline=deadline_ts,
    )
    deal = EscrowDeal(
        id=deal_id,
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        amount_eth=exact_eth_dec,
        chain_id=CHAIN_ID_ANVIL,
        token_address=ETH_SENTINEL_ADDRESS,
        token_symbol="ETH",
        token_decimals=18,
        amount_base_units=exact_wei_str,
        fee_bps=250,
        treasury_address=ANVIL_DEFAULT_TREASURY_ADDRESS,
        agreement_version=1,
        previous_agreement_hash="0x" + "0" * 64,
        contract_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        contract_version="v3",
        deadline_ts=deadline_ts,
        agreement_hash=ag_hash,
    )
    db_session.add(deal)
    await db_session.commit()

    # 1. Request V3 challenge over real HTTP JSON
    ch_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/challenge",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert ch_resp.status_code == 200
    # Raw JSON text MUST encode amount as quoted decimal string, not JSON number
    assert f'"amount":"{exact_wei_str}"' in ch_resp.text.replace(" ", "")
    ch_json = ch_resp.json()
    assert type(ch_json["message"]["amount"]) is str
    assert ch_json["message"]["amount"] == exact_wei_str

    # 2. Sign parsed HTTP JSON payload and verify via API
    typed_data = {
        "types": ch_json["types"],
        "primaryType": ch_json["primary_type"],
        "domain": ch_json["domain"],
        "message": ch_json["message"],
    }
    buyer_sig = _sign_typed_data_json(typed_data, BUYER_PK)
    v_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/verify",
        json={"nonce": ch_json["nonce"], "signature": buyer_sig},
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert v_resp.status_code == 200
    assert v_resp.json()["verified"] is True

    # 3. Also sign seller consent and verify contract-payload exactness
    s_ch_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/challenge",
        headers={"Authorization": f"Bearer {seller_token}"},
    )
    assert s_ch_resp.status_code == 200
    s_json = s_ch_resp.json()
    assert type(s_json["message"]["amount"]) is str
    assert s_json["message"]["amount"] == exact_wei_str
    seller_sig = _sign_typed_data_json(
        {
            "types": s_json["types"],
            "primaryType": s_json["primary_type"],
            "domain": s_json["domain"],
            "message": s_json["message"],
        },
        SELLER_PK,
    )
    sv_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/verify",
        json={"nonce": s_json["nonce"], "signature": seller_sig},
        headers={"Authorization": f"Bearer {seller_token}"},
    )
    assert sv_resp.status_code == 200
    assert sv_resp.json()["both_consented"] is True

    payload_resp = await client.get(
        f"/api/v1/escrow/deals/{deal.id}/contract-payload",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert payload_resp.status_code == 200
    payload_json = payload_resp.json()
    assert type(payload_json["agreement"]["amount"]) is str
    assert payload_json["agreement"]["amount"] == exact_wei_str

    # 4. V3 Amendment challenge exactness & signature verification
    amend_wei = "2512345678901234567"
    prop_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/amendments/propose",
        json={"amount_base_units": amend_wei, "delivery_deadline": deadline_ts + 3600},
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert prop_resp.status_code == 201

    am_ch_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/amendments/2/challenge",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert am_ch_resp.status_code == 200
    assert f'"amount":"{amend_wei}"' in am_ch_resp.text.replace(" ", "")
    am_json = am_ch_resp.json()
    assert type(am_json["message"]["amount"]) is str
    assert am_json["message"]["amount"] == amend_wei

    am_sig = _sign_typed_data_json(
        {
            "types": am_json["types"],
            "primaryType": am_json["primary_type"],
            "domain": am_json["domain"],
            "message": am_json["message"],
        },
        BUYER_PK,
    )
    am_ver = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/amendments/2/verify",
        json={"nonce": am_json["nonce"], "signature": am_sig},
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert am_ver.status_code == 200
    assert am_ver.json()["verified"] is True


@pytest.mark.asyncio
async def test_v2_consent_regression_and_string_amount_transport(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    monkeypatch.setattr("app.services.consent_service.get_settings", lambda: settings)

    buyer_token, buyer = await _register_and_login(
        client, db_session,
        email=f"b_v2_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
        wallet_address=BUYER_WALLET,
    )
    seller_token, seller = await _register_and_login(
        client, db_session,
        email=f"s_v2_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.SELLER,
        wallet_address=SELLER_WALLET,
    )

    exact_wei_str = "1512345678901234567"
    exact_eth = Decimal("1.512345678901234567")
    deadline_ts = int(time.time()) + 86400

    req = Requirement(
        buyer_id=buyer.id,
        title="V2 Precision Regression Requirement",
        description="Ensure V2 challenge JSON uses exact string amount.",
        category="software",
    )
    db_session.add(req)
    await db_session.flush()

    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=exact_eth,
        price_base_units=exact_wei_str,
        delivery_deadline=deadline_ts,
        terms="V2 consent non-regression terms.",
        status=OfferStatus.ACCEPTED,
    )
    db_session.add(offer)
    await db_session.flush()

    _, v2_hash = agreement_service.generate_canonical_hash_for_entities(offer, req)
    deal = EscrowDeal(
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        amount_eth=exact_eth,
        amount_base_units=exact_wei_str,
        contract_address=ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
        contract_version="v2",
        deadline_ts=deadline_ts,
        agreement_hash=v2_hash,
    )
    db_session.add(deal)
    await db_session.commit()

    ch_resp = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/challenge",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert ch_resp.status_code == 200
    ch_json = ch_resp.json()
    assert ch_json["domain"]["version"] == "1"
    assert type(ch_json["message"]["amount"]) is str
    assert ch_json["message"]["amount"] == exact_wei_str

    sig_b = _sign_typed_data_json(
        {
            "types": ch_json["types"],
            "primaryType": ch_json["primary_type"],
            "domain": ch_json["domain"],
            "message": ch_json["message"],
        },
        BUYER_PK,
    )
    v_b = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/verify",
        json={"nonce": ch_json["nonce"], "signature": sig_b},
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert v_b.status_code == 200
    assert v_b.json()["verified"] is True

    s_ch = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/challenge",
        headers={"Authorization": f"Bearer {seller_token}"},
    )
    assert s_ch.status_code == 200
    s_json = s_ch.json()
    sig_s = _sign_typed_data_json(
        {
            "types": s_json["types"],
            "primaryType": s_json["primary_type"],
            "domain": s_json["domain"],
            "message": s_json["message"],
        },
        SELLER_PK,
    )
    v_s = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/consent/verify",
        json={"nonce": s_json["nonce"], "signature": sig_s},
        headers={"Authorization": f"Bearer {seller_token}"},
    )
    assert v_s.status_code == 200
    assert v_s.json()["can_fund"] is True

    payload = await client.get(
        f"/api/v1/escrow/deals/{deal.id}/contract-payload",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert payload.status_code == 200
    assert payload.json()["contract_version"] == "v2"
    assert payload.json()["agreement"]["amount"] == exact_wei_str


# ─────────────────────────────────────────────────────────────────────────────
# 3. AUD-10.20-05: GET /api/v1/escrow/tokens Endpoint
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tokens_endpoint_requires_authentication(client: AsyncClient):
    resp = await client.get("/api/v1/escrow/tokens")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_tokens_endpoint_anvil_and_sepolia_isolation_and_metadata(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    reg = TokenRegistry(settings=settings)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg)

    user_token, _ = await _register_and_login(
        client, db_session,
        email=f"tok_user_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
    )

    # 1. Default chain resolves to Anvil (31337)
    anvil_resp = await client.get(
        "/api/v1/escrow/tokens",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert anvil_resp.status_code == 200
    anvil_data = anvil_resp.json()
    assert anvil_data["chain_id"] == CHAIN_ID_ANVIL
    assert anvil_data["v3_contract_address"] == ANVIL_DEFAULT_V3_CONTRACT_ADDRESS
    assert "rpc_url" not in anvil_data

    by_sym = {t["symbol"]: t for t in anvil_data["tokens"]}
    assert set(by_sym.keys()) == {"ETH", "USDC", "USDT"}
    assert all(t["chain_id"] == CHAIN_ID_ANVIL for t in anvil_data["tokens"])

    assert by_sym["ETH"]["token_address"] == ETH_SENTINEL_ADDRESS
    assert by_sym["ETH"]["decimals"] == 18
    assert by_sym["ETH"]["is_native"] is True
    assert by_sym["ETH"]["token_type"] == "NATIVE"
    # Cold offline verification without reachable Anvil RPC fails closed to FAILED
    assert by_sym["ETH"]["trust_level"] == "FAILED"
    assert by_sym["ETH"]["on_chain_allowed"] is False
    assert by_sym["ETH"]["can_fund"] is False

    assert by_sym["USDC"]["token_address"] == ANVIL_USDC
    assert by_sym["USDC"]["decimals"] == 6
    assert by_sym["USDC"]["is_native"] is False
    assert by_sym["USDT"]["token_address"] == ANVIL_USDT
    assert by_sym["USDT"]["decimals"] == 6
    assert by_sym["USDT"]["is_native"] is False
    # Zero cross-chain leakage
    assert SEPOLIA_USDC_OFFICIAL not in anvil_resp.text
    assert SEPOLIA_USDT not in anvil_resp.text

    # 2. Explicit chain_id=11155111 returns only Sepolia tokens
    sep_resp = await client.get(
        "/api/v1/escrow/tokens?chain_id=11155111",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert sep_resp.status_code == 200
    sep_data = sep_resp.json()
    assert sep_data["chain_id"] == CHAIN_ID_SEPOLIA
    assert sep_data["v3_contract_address"] == SEPOLIA_V3
    sep_by_sym = {t["symbol"]: t for t in sep_data["tokens"]}
    assert set(sep_by_sym.keys()) == {"ETH", "USDC", "USDT"}
    assert all(t["chain_id"] == CHAIN_ID_SEPOLIA for t in sep_data["tokens"])
    assert sep_by_sym["USDC"]["token_address"] == SEPOLIA_USDC_OFFICIAL
    assert sep_by_sym["USDT"]["token_address"] == SEPOLIA_USDT
    assert ANVIL_USDC not in sep_resp.text
    assert ANVIL_USDT not in sep_resp.text


@pytest.mark.asyncio
async def test_tokens_endpoint_distinguishes_operator_permission_allowlist_delisted_and_scrubs_secrets(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    reg = TokenRegistry(settings=settings)

    # ETH: Verified & allowed & enabled -> can_fund=True
    _mark_verified(reg, CHAIN_ID_ANVIL, "ETH")

    # USDC: On-chain allowed & verified, but operator disabled funding -> can_fund=False
    usdc_meta = reg.get_token(CHAIN_ID_ANVIL, "USDC")
    reg._tokens[(CHAIN_ID_ANVIL, "USDC")] = TokenMetadata(
        symbol=usdc_meta.symbol,
        name=usdc_meta.name,
        chain_id=usdc_meta.chain_id,
        token_address=usdc_meta.token_address,
        decimals=usdc_meta.decimals,
        token_type=usdc_meta.token_type,
        is_enabled=False,
        operator_funding_permitted=False,
        is_funding_permitted=False,
        on_chain_allowed=True,
        trust_level=TrustLevel.VERIFIED,
        verified_at=time.time(),
        verified_at_monotonic=time.monotonic(),
    )

    # USDT: Operator permitted, but delisted/FAILED on-chain with raw secret URL in failure text -> scrubbed & can_fund=False
    usdt_meta = reg.get_token(CHAIN_ID_ANVIL, "USDT")
    reg._tokens[(CHAIN_ID_ANVIL, "USDT")] = TokenMetadata(
        symbol=usdt_meta.symbol,
        name=usdt_meta.name,
        chain_id=usdt_meta.chain_id,
        token_address=usdt_meta.token_address,
        decimals=usdt_meta.decimals,
        token_type=usdt_meta.token_type,
        is_enabled=True,
        operator_funding_permitted=True,
        is_funding_permitted=False,
        on_chain_allowed=False,
        trust_level=TrustLevel.FAILED,
        verification_failure_reason=(
            "Token delisted via https://eth-sepolia.g.alchemy.com/v2/secret_api_key_999"
        ),
    )

    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg)

    user_token, _ = await _register_and_login(
        client, db_session,
        email=f"tok_perm_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.SELLER,
    )

    resp = await client.get(
        "/api/v1/escrow/tokens?chain_id=31337",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 200
    assert "secret_api_key_999" not in resp.text

    by_sym = {t["symbol"]: t for t in resp.json()["tokens"]}
    assert by_sym["ETH"]["can_fund"] is True
    assert by_sym["ETH"]["on_chain_allowed"] is True
    assert by_sym["ETH"]["operator_funding_permitted"] is True

    assert by_sym["USDC"]["is_enabled"] is False
    assert by_sym["USDC"]["operator_funding_permitted"] is False
    assert by_sym["USDC"]["on_chain_allowed"] is True
    assert by_sym["USDC"]["can_fund"] is False

    assert by_sym["USDT"]["is_enabled"] is True
    assert by_sym["USDT"]["operator_funding_permitted"] is True
    assert by_sym["USDT"]["on_chain_allowed"] is False
    assert by_sym["USDT"]["trust_level"] == "FAILED"
    assert by_sym["USDT"]["can_fund"] is False
    assert "[REDACTED]" in (by_sym["USDT"]["verification_failure_reason"] or "")


@pytest.mark.asyncio
async def test_tokens_endpoint_rejects_unsupported_chain_and_missing_invalid_registry(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    user_token, _ = await _register_and_login(
        client, db_session,
        email=f"tok_err_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
    )

    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL, sepolia_v3=None)
    reg = TokenRegistry(settings=settings)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg)

    # 1. Unsupported chains fail with 400
    for bad_chain in (1, 137, 42161):
        bad_resp = await client.get(
            f"/api/v1/escrow/tokens?chain_id={bad_chain}",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert bad_resp.status_code == 400

    # 2. Missing Sepolia V3 address fails closed with 503
    missing_sep = await client.get(
        "/api/v1/escrow/tokens?chain_id=11155111",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert missing_sep.status_code == 503

    # 3. Invalid Anvil V3 address fails closed with 503
    bad_anvil_settings = Settings(
        chain_id=CHAIN_ID_ANVIL,
        escrow_v3_contract_address="not-an-address",
    )
    bad_reg = TokenRegistry(settings=bad_anvil_settings)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: bad_anvil_settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: bad_reg)

    invalid_anvil = await client.get(
        "/api/v1/escrow/tokens?chain_id=31337",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert invalid_anvil.status_code == 503

    # 4. Empty registry fails closed with 503
    empty_reg = TokenRegistry(settings=_verified_registry_settings(chain_id=CHAIN_ID_ANVIL))
    empty_reg._tokens.clear()
    monkeypatch.setattr(
        "app.services.escrow_service.get_settings",
        lambda: _verified_registry_settings(chain_id=CHAIN_ID_ANVIL),
    )
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: empty_reg)

    empty_resp = await client.get(
        "/api/v1/escrow/tokens?chain_id=31337",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert empty_resp.status_code == 503


# ─────────────────────────────────────────────────────────────────────────────
# 4. AUD-10.22-01..03: Boundary Hardening Regression Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_base_unit_str_equality_hashing_and_serialization_invariants():
    b1 = BaseUnitStr("1")
    b0 = BaseUnitStr("0")

    assert b1 == "1"
    assert "1" == b1
    assert (b1 == 1) is False
    assert (1 == b1) is False
    assert (b1 == True) is False  # noqa: E712
    assert (True == b1) is False  # noqa: E712
    assert (b0 == False) is False  # noqa: E712
    assert (False == b0) is False  # noqa: E712

    # Hash consistency whenever equality is True
    assert hash(b1) == hash("1")
    assert len({b1, "1"}) == 1
    assert len({b1, 1}) == 2
    lookup = {b1: "ok"}
    assert lookup["1"] == "ok"
    assert 1 not in lookup
    assert True not in lookup

    assert str(b1) == "1"
    assert int(b1) == 1

    # Large uint256 boundary and overflow check
    above_js = JS_MAX_SAFE_INTEGER + 1
    big = to_exact_uint256_str(above_js)
    assert isinstance(big, BaseUnitStr)
    assert big == str(above_js)
    assert int(big) == above_js
    assert json.dumps({"amount": big}) == f'{{"amount": "{above_js}"}}'

    max_u256 = to_exact_uint256_str(UINT256_MAX)
    assert int(max_u256) == UINT256_MAX
    with pytest.raises(ValueError):
        to_exact_uint256_str(UINT256_MAX + 1)


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"anvil_usdc_contract_address": "not-an-address"},
        {"anvil_usdt_contract_address": "0x12345"},
        {"sepolia_usdc_contract_address": "not-an-address"},
        {"sepolia_usdt_contract_address": ETH_SENTINEL_ADDRESS},
        {"anvil_usdc_contract_address": ETH_SENTINEL_ADDRESS},
    ],
)
def test_token_registry_rejects_malformed_or_zero_erc20_config(bad_cfg: dict):
    s = Settings(chain_id=CHAIN_ID_ANVIL, **bad_cfg)
    with pytest.raises(TokenConfigurationError):
        TokenRegistry(settings=s)


def test_token_registry_rejects_same_chain_duplicates_and_allows_cross_chain_reuse():
    # 1. Duplicate address with different symbols on same chain fails closed
    dup_anvil = Settings(
        chain_id=CHAIN_ID_ANVIL,
        anvil_usdc_contract_address=ANVIL_USDC,
        anvil_usdt_contract_address=ANVIL_USDC,
    )
    with pytest.raises(TokenConfigurationError, match="Duplicate token address"):
        TokenRegistry(settings=dup_anvil)

    dup_sepolia = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        sepolia_usdc_contract_address=SEPOLIA_USDC_OFFICIAL,
        sepolia_usdt_contract_address=SEPOLIA_USDC_OFFICIAL,
    )
    with pytest.raises(TokenConfigurationError, match="Duplicate token address"):
        TokenRegistry(settings=dup_sepolia)

    # 2. Same address across DIFFERENT chains is preserved safely & isolated
    cross_chain = Settings(
        chain_id=CHAIN_ID_ANVIL,
        anvil_usdc_contract_address=ANVIL_USDC,
        sepolia_usdc_contract_address=ANVIL_USDC,
    )
    reg = TokenRegistry(settings=cross_chain)
    assert reg.get_token(CHAIN_ID_ANVIL, "USDC").chain_id == CHAIN_ID_ANVIL
    assert reg.get_token(CHAIN_ID_SEPOLIA, "USDC").chain_id == CHAIN_ID_SEPOLIA

    # 3. Direct registry duplicate variants (same symbol, different decimals/permissions/allowlist)
    base_reg = TokenRegistry(settings=_verified_registry_settings(chain_id=CHAIN_ID_ANVIL))
    dup_same_sym = [
        TokenMetadata("USDC", "USDC A", CHAIN_ID_ANVIL, ANVIL_USDC, 6, TokenType.ERC20),
        TokenMetadata(" usdc ", "USDC B", CHAIN_ID_ANVIL, ANVIL_USDT, 8, TokenType.ERC20),
    ]
    with pytest.raises(TokenConfigurationError, match="Conflicting duplicate symbol"):
        TokenRegistry.validate_chain_tokens(dup_same_sym, CHAIN_ID_ANVIL)

    dup_diff_state = [
        TokenMetadata("USDC", "USDC", CHAIN_ID_ANVIL, ANVIL_USDC, 6, TokenType.ERC20, is_enabled=True, on_chain_allowed=True),
        TokenMetadata("USDT", "USDT", CHAIN_ID_ANVIL, ANVIL_USDC, 8, TokenType.ERC20, is_enabled=False, on_chain_allowed=False),
    ]
    with pytest.raises(TokenConfigurationError, match="Duplicate token address"):
        TokenRegistry.validate_chain_tokens(dup_diff_state, CHAIN_ID_ANVIL)


@pytest.mark.asyncio
async def test_tokens_endpoint_fails_closed_on_duplicate_or_mismatched_registry_entries(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    user_token, _ = await _register_and_login(
        client, db_session,
        email=f"tok_dup_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
    )

    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    reg = TokenRegistry(settings=settings)
    # Inject duplicate address under USDT matching USDC
    usdt = reg.get_token(CHAIN_ID_ANVIL, "USDT")
    reg._tokens[(CHAIN_ID_ANVIL, "USDT")] = TokenMetadata(
        symbol=usdt.symbol,
        name=usdt.name,
        chain_id=CHAIN_ID_ANVIL,
        token_address=ANVIL_USDC,
        decimals=usdt.decimals,
        token_type=TokenType.ERC20,
    )
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg)

    resp = await client.get(
        "/api/v1/escrow/tokens?chain_id=31337",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 503


def test_strict_financial_and_identity_pydantic_validation():
    now = datetime.now(timezone.utc)

    # Valid legacy V1/V2 with nullable fields and valid V3 EscrowDealRead
    valid_legacy = EscrowDealRead(
        id=uuid.uuid4(),
        offer_id=uuid.uuid4(),
        buyer_id=uuid.uuid4(),
        seller_id=uuid.uuid4(),
        chain_deal_id=0,
        fund_tx_hash=None,
        amount_eth=1.0,
        chain_id=None,
        token_address=None,
        token_symbol=None,
        token_decimals=None,
        amount_base_units=None,
        fee_bps=None,
        treasury_address=None,
        agreement_version=None,
        previous_agreement_hash=None,
        deadline_ts=1800000000,
        agreement_hash=None,
        on_chain_state=None,
        created_at=now,
        updated_at=now,
    )
    assert valid_legacy.chain_id is None
    assert valid_legacy.fee_bps is None

    # Invalid booleans, floats, numeric strings, negative, and out-of-range fields on EscrowDealRead
    bad_deal_kwargs = [
        {"chain_id": True},
        {"chain_id": False},
        {"chain_id": 31337.0},
        {"chain_id": "31337"},
        {"chain_id": 0},
        {"chain_id": -1},
        {"token_decimals": True},
        {"token_decimals": 18.5},
        {"token_decimals": "18"},
        {"token_decimals": -1},
        {"token_decimals": 256},
        {"fee_bps": True},
        {"fee_bps": 250.0},
        {"fee_bps": "250"},
        {"fee_bps": -1},
        {"fee_bps": 501},
        {"agreement_version": True},
        {"agreement_version": 0},
        {"agreement_version": -1},
        {"agreement_version": "1"},
        {"deadline_ts": True},
        {"deadline_ts": 0},
        {"deadline_ts": -1},
        {"deadline_ts": "1800000000"},
        {"chain_deal_id": True},
        {"chain_deal_id": -1},
    ]
    for bad in bad_deal_kwargs:
        base_kwargs = {
            "id": uuid.uuid4(),
            "offer_id": uuid.uuid4(),
            "buyer_id": uuid.uuid4(),
            "seller_id": uuid.uuid4(),
            "chain_deal_id": 1,
            "fund_tx_hash": None,
            "amount_eth": 1.0,
            "deadline_ts": 1800000000,
            "agreement_hash": None,
            "on_chain_state": None,
            "created_at": now,
            "updated_at": now,
        }
        base_kwargs.update(bad)
        with pytest.raises(ValidationError):
            EscrowDealRead(**base_kwargs)

    # ConsentChallengeResponse top-level & domain strictness
    for bad_cid in (True, False, 31337.5, "31337", 0, -31337, UINT256_MAX + 1):
        with pytest.raises(ValidationError):
            ConsentChallengeResponse(
                domain={"name": "CipherTrade", "version": "3", "chainId": bad_cid},
                types={"AgreementConsent": [{"name": "amount", "type": "uint256"}]},
                message={"amount": "100", "deadline": 1800000000},
                nonce="a" * 64,
                deadline=1800000000,
            )

    for bad_dl in (True, False, 1800000000.0, "1800000000", 0, -1, UNIX_TIMESTAMP_MAX + 1, UINT256_MAX):
        with pytest.raises(ValidationError):
            ConsentChallengeResponse(
                domain={"name": "CipherTrade", "version": "3", "chainId": 31337},
                types={"AgreementConsent": [{"name": "amount", "type": "uint256"}]},
                message={"amount": "100", "deadline": 1800000000},
                nonce="a" * 64,
                deadline=bad_dl,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError):
            ConsentChallengeResponse(
                domain={"name": "CipherTrade", "version": "3", "chainId": 31337},
                types={"AgreementConsent": [{"name": "amount", "type": "uint256"}]},
                message={"amount": "100", "deadline": bad_dl},
                nonce="a" * 64,
                deadline=1800000000,
            )

    # CommercialAgreementV3Payload strict integer fields + amount_wei property
    v3_ok = CommercialAgreementV3Payload(
        agreementHash="0x" + "1" * 64,
        previousAgreementHash="0x" + "0" * 64,
        agreementVersion=1,
        offerId=str(uuid.uuid4()),
        dealId=str(uuid.uuid4()),
        buyer=BUYER_WALLET,
        seller=SELLER_WALLET,
        token=ETH_SENTINEL_ADDRESS,
        amount="25000000",
        feeBps=250,
        treasury=ANVIL_DEFAULT_TREASURY_ADDRESS,
        deliveryDeadline=1800000000,
    )
    assert v3_ok.amount == "25000000"
    assert v3_ok.amount_wei == 25000000

    for bad_field in (
        {"agreementVersion": True},
        {"agreementVersion": 0},
        {"agreementVersion": "1"},
        {"feeBps": True},
        {"feeBps": -1},
        {"feeBps": 501},
        {"feeBps": "250"},
        {"deliveryDeadline": False},
        {"deliveryDeadline": "1800000000"},
    ):
        kw = v3_ok.model_dump()
        kw.update(bad_field)
        with pytest.raises(ValidationError):
            CommercialAgreementV3Payload(**kw)

    with pytest.raises(ValidationError):
        PartyConsentProofPayload(nonce="a" * 64, deadline=True, signature="0x" + "1" * 130)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EscrowDealCreate(offer_id=uuid.uuid4(), token_decimals=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EscrowTokenRead(
            chain_id=True,  # type: ignore[arg-type]
            token_address=ETH_SENTINEL_ADDRESS,
            symbol="ETH",
            name="Ether",
            decimals=18,
            token_type="NATIVE",
            is_native=True,
            is_enabled=True,
            operator_funding_permitted=True,
            on_chain_allowed=True,
            is_funding_permitted=True,
            can_fund=True,
            trust_level="VERIFIED",
        )
    with pytest.raises(ValidationError):
        EscrowTokenListResponse(chain_id=True, tokens=[])  # type: ignore[arg-type]


def test_aud_10_24_02_marketplace_schema_consistency_and_precision(monkeypatch: pytest.MonkeyPatch):
    """
    Phase 6.2.2.3.10.25 (AUD-10.24-02): Verify OfferCreate, OfferUpdate,
    RequirementCreate, RequirementUpdate, and EscrowDealCreate enforce strict numeric
    domain bounds while preserving legacy float compatibility and exact uint256 strings.
    """
    from app.schemas.offers import OfferCreate, OfferUpdate
    from app.schemas.requirements import RequirementCreate, RequirementUpdate

    settings = _verified_registry_settings()
    reg = TokenRegistry(settings=settings)
    monkeypatch.setattr(token_registry_module, "_registry_instance", reg)
    monkeypatch.setattr("app.schemas.offers.get_settings", lambda: settings)
    monkeypatch.setattr("app.schemas.requirements.get_settings", lambda: settings)
    req_id = uuid.uuid4()
    offer_id = uuid.uuid4()
    future_ts = int(time.time()) + 86400

    # 1. Valid legacy ETH & V3 ERC-20 payloads succeed identically
    rc_eth = RequirementCreate(
        title="Valid ETH Requirement",
        description="A valid buyer requirement for ETH testing.",
        category="blockchain",
        budget_min=0.5,
        budget_max=1.5,
        currency="ETH",
        token_decimals=18,
    )
    assert rc_eth.token_decimals == 18

    rc_usdc = RequirementCreate(
        title="Valid USDC Requirement",
        description="A valid buyer requirement for USDC testing.",
        category="blockchain",
        budget_min=10.0,
        currency="USDC",
        token_decimals=6,
    )
    assert rc_usdc.token_decimals == 6

    oc_legacy = OfferCreate(
        requirement_id=req_id,
        price_eth=1.25,
        delivery_deadline=future_ts,
        terms="Valid legacy V1/V2 ETH offer terms here.",
    )
    assert oc_legacy.delivery_deadline == future_ts
    assert oc_legacy.token_decimals == 18

    # 2. Strict rejections on bool / float / negative / out-of-range / string integer fields
    for bad_dec in (True, False, 18.0, "18", -1, 256):
        with pytest.raises(ValidationError):
            RequirementCreate(
                title="Invalid Decimals Requirement",
                description="Should reject non-strict token_decimals.",
                category="blockchain",
                token_decimals=bad_dec,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError):
            RequirementUpdate(token_decimals=bad_dec)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            OfferCreate(
                requirement_id=req_id,
                price_eth=1.0,
                token_decimals=bad_dec,  # type: ignore[arg-type]
                delivery_deadline=future_ts,
                terms="Valid length offer terms here.",
            )

    for bad_dl in (True, False, float(future_ts), str(future_ts), 0, -1, UNIX_TIMESTAMP_MAX + 1, UINT256_MAX):
        with pytest.raises(ValidationError):
            OfferCreate(
                requirement_id=req_id,
                price_eth=1.0,
                delivery_deadline=bad_dl,  # type: ignore[arg-type]
                terms="Valid length offer terms here.",
            )
        with pytest.raises(ValidationError):
            OfferUpdate(delivery_deadline=bad_dl)  # type: ignore[arg-type]

    assert OfferCreate(
        requirement_id=req_id,
        price_eth=1.0,
        delivery_deadline=UNIX_TIMESTAMP_MAX,
        terms="Valid length offer terms max ts.",
    ).delivery_deadline == UNIX_TIMESTAMP_MAX

    # 3. EscrowDealCreate.amount_base_units requires exact base-10 string and rejects bool/float/int/malformed
    ed_ok_legacy = EscrowDealCreate(offer_id=offer_id, amount_eth=1.5)
    assert ed_ok_legacy.amount_base_units is None

    unsafe_str = str(JS_MAX_SAFE_INTEGER + 77)
    ed_unsafe = EscrowDealCreate(offer_id=offer_id, amount_base_units=unsafe_str)
    assert ed_unsafe.amount_base_units == unsafe_str
    assert type(ed_unsafe.amount_base_units) is str

    ed_max = EscrowDealCreate(offer_id=offer_id, amount_base_units=str(UINT256_MAX))
    assert ed_max.amount_base_units == str(UINT256_MAX)

    for bad_bu in (True, False, 1.5, 1000000000000000000, "-1", "01", "1e18", " 1 ", "not-digits", str(UINT256_MAX + 1)):
        with pytest.raises(ValidationError):
            EscrowDealCreate(offer_id=offer_id, amount_base_units=bad_bu)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_aud_10_24_02_http_marketplace_endpoints_reject_coercion_and_preserve_legacy(
    client: AsyncClient,
    db_session: AsyncSession,
):
    """
    Phase 6.2.2.3.10.25 (AUD-10.24-02): End-to-end HTTP verification that /requirements,
    /offers, and /escrow/deals reject coerced booleans/floats/bad amount_base_units with 422
    while preserving standard buyer/seller/escrow creation.
    """
    buyer_tok, _ = await _register_and_login(
        client,
        db_session,
        email="buyer_10_25_mkt@test.com",
        role=UserRole.BUYER,
        wallet_address=BUYER_WALLET,
    )
    seller_tok, _ = await _register_and_login(
        client,
        db_session,
        email="seller_10_25_mkt@test.com",
        role=UserRole.SELLER,
        wallet_address=SELLER_WALLET,
    )

    # Rejected coerced requirement token_decimals
    r_req_bad = await client.post(
        "/api/v1/requirements",
        json={
            "title": "Bad Decimals Req",
            "description": "Buyer sends boolean token_decimals.",
            "category": "blockchain",
            "token_decimals": True,
        },
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_req_bad.status_code == 422

    # Legitimate requirement succeeds
    r_req_ok = await client.post(
        "/api/v1/requirements",
        json={
            "title": "Valid ETH Requirement 10.25",
            "description": "Valid requirement for legacy/V3 compatibility check.",
            "category": "blockchain",
            "budget_min": 0.5,
            "budget_max": 2.0,
        },
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_req_ok.status_code == 201
    req_id = r_req_ok.json()["id"]

    # Rejected coerced offer delivery_deadline
    r_off_bad = await client.post(
        "/api/v1/offers",
        json={
            "requirement_id": req_id,
            "price_eth": 1.0,
            "delivery_deadline": True,
            "terms": "Boolean deadline must be rejected at schema boundary.",
        },
        headers={"Authorization": f"Bearer {seller_tok}"},
    )
    assert r_off_bad.status_code == 422

    # Legitimate offer + accept
    deadline = int(time.time()) + 86400 * 2
    r_off_ok = await client.post(
        "/api/v1/offers",
        json={
            "requirement_id": req_id,
            "price_eth": 1.0,
            "delivery_deadline": deadline,
            "terms": "Legitimate ETH offer terms for escrow compatibility.",
        },
        headers={"Authorization": f"Bearer {seller_tok}"},
    )
    assert r_off_ok.status_code == 201
    offer_id = r_off_ok.json()["id"]

    r_acc = await client.post(
        f"/api/v1/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_acc.status_code == 200

    # Rejected malformed amount_base_units on /api/v1/escrow/deals
    r_deal_bad = await client.post(
        "/api/v1/escrow/deals",
        json={"offer_id": offer_id, "amount_base_units": "not-a-uint256"},
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_deal_bad.status_code == 422

    # Legitimate deal creation succeeds
    r_deal_ok = await client.post(
        "/api/v1/escrow/deals",
        json={"offer_id": offer_id},
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_deal_ok.status_code == 201
    assert r_deal_ok.json()["amount_base_units"] == "1000000000000000000"


# ─────────────────────────────────────────────────────────────────────────────
# 7. AUD-10.33-01: Cold Token Registry Verification, Fail-Closed & Concurrency
# ─────────────────────────────────────────────────────────────────────────────


def _build_mock_web3_for_chain(
    *,
    chain_id: int,
    v3_address: str,
    allowed_tokens: set[str],
    decimals_by_token: dict[str, int] | None = None,
    v3_bytecode: bytes = b"\x60\x80\x60\x40",
    connected: bool = True,
    rpc_chain_id: int | None = None,
    on_allowlist_call: list[str] | None = None,
):
    decimals_map = {k.lower(): v for k, v in (decimals_by_token or {}).items()}
    allowed_lower = {addr.lower() for addr in allowed_tokens}
    chk_v3 = Web3.to_checksum_address(v3_address).lower()

    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = connected
    mock_w3.eth.chain_id = rpc_chain_id if rpc_chain_id is not None else chain_id

    def _get_code(addr: str):
        if addr.lower() == chk_v3:
            return v3_bytecode
        return b"\x60\x80\x60\x40"

    mock_w3.eth.get_code.side_effect = _get_code

    def _contract(address: str, abi=None):
        c = MagicMock()
        if address.lower() == chk_v3:
            def _is_token_allowed(tok: str):
                if on_allowlist_call is not None:
                    on_allowlist_call.append(tok)
                call_mock = MagicMock()
                call_mock.call.return_value = tok.lower() in allowed_lower
                return call_mock

            c.functions.isTokenAllowed.side_effect = _is_token_allowed
        else:
            dec = decimals_map.get(address.lower(), 6)
            c.functions.decimals.return_value.call.return_value = dec
            c.functions.symbol.return_value.call.return_value = "USDC" if dec == 6 else "ERC20"
        return c

    mock_w3.eth.contract.side_effect = _contract
    return mock_w3


@pytest.mark.asyncio
async def test_cold_tokens_endpoint_verifies_on_first_request_and_restart(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """First GET /tokens after cold startup or simulated restart returns VERIFIED & fundable tokens."""
    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    mock_w3 = _build_mock_web3_for_chain(
        chain_id=CHAIN_ID_ANVIL,
        v3_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        allowed_tokens={ETH_SENTINEL_ADDRESS, ANVIL_USDC, ANVIL_USDT},
        decimals_by_token={ANVIL_USDC: 6, ANVIL_USDT: 6},
    )
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.core.token_registry.get_web3", lambda *a, **kw: mock_w3)

    user_token, _ = await _register_and_login(
        client,
        db_session,
        email=f"cold_tok_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
    )

    # First cold registry instance (initial startup)
    reg1 = TokenRegistry(settings=settings)
    assert reg1.get_token(CHAIN_ID_ANVIL, "ETH").trust_level == TrustLevel.CONFIGURED
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg1)

    resp1 = await client.get(
        "/api/v1/escrow/tokens",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp1.status_code == 200
    by_sym1 = {t["symbol"]: t for t in resp1.json()["tokens"]}
    for sym in ("ETH", "USDC", "USDT"):
        assert by_sym1[sym]["trust_level"] == "VERIFIED"
        assert by_sym1[sym]["on_chain_allowed"] is True
        assert by_sym1[sym]["can_fund"] is True

    # Simulated backend restart (brand-new TokenRegistry instance in CONFIGURED state)
    reg2 = TokenRegistry(settings=settings)
    assert reg2.get_token(CHAIN_ID_ANVIL, "USDC").trust_level == TrustLevel.CONFIGURED
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg2)

    resp2 = await client.get(
        "/api/v1/escrow/tokens",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp2.status_code == 200
    by_sym2 = {t["symbol"]: t for t in resp2.json()["tokens"]}
    for sym in ("ETH", "USDC", "USDT"):
        assert by_sym2[sym]["trust_level"] == "VERIFIED"
        assert by_sym2[sym]["on_chain_allowed"] is True
        assert by_sym2[sym]["can_fund"] is True


@pytest.mark.asyncio
async def test_cold_tokens_endpoint_rpc_failures_and_missing_v3_config(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cold verification fails closed on RPC disconnect, missing Sepolia RPC, missing/wrong V3 address, or delisted token."""
    user_token, _ = await _register_and_login(
        client,
        db_session,
        email=f"cold_fail_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.BUYER,
    )

    # 1. Failed RPC connection -> HTTP 200 with FAILED & can_fund=False
    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    disconnected_w3 = _build_mock_web3_for_chain(
        chain_id=CHAIN_ID_ANVIL,
        v3_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        allowed_tokens=set(),
        connected=False,
    )
    reg_rpc_fail = TokenRegistry(settings=settings)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg_rpc_fail)
    monkeypatch.setattr("app.core.token_registry.get_web3", lambda *a, **kw: disconnected_w3)

    r_disc = await client.get("/api/v1/escrow/tokens", headers={"Authorization": f"Bearer {user_token}"})
    assert r_disc.status_code == 200
    for tok in r_disc.json()["tokens"]:
        assert tok["trust_level"] == "FAILED"
        assert tok["on_chain_allowed"] is False
        assert tok["can_fund"] is False

    # 2. Missing Sepolia RPC URL -> fails closed cleanly (no HTTP 400 crash)
    no_sep_rpc_settings = Settings(
        chain_id=CHAIN_ID_SEPOLIA,
        sepolia_web3_rpc_url=None,
        sepolia_escrow_v3_contract_address=SEPOLIA_V3,
        sepolia_usdc_contract_address=SEPOLIA_USDC_OFFICIAL,
        sepolia_usdt_contract_address=SEPOLIA_USDT,
        sepolia_treasury_address=SEPOLIA_TREASURY,
    )
    reg_no_sep_rpc = TokenRegistry(settings=no_sep_rpc_settings)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: no_sep_rpc_settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg_no_sep_rpc)
    r_no_rpc = await client.get("/api/v1/escrow/tokens?chain_id=11155111", headers={"Authorization": f"Bearer {user_token}"})
    assert r_no_rpc.status_code == 200
    for tok in reg_no_sep_rpc.get_all_tokens(CHAIN_ID_SEPOLIA):
        assert tok.trust_level == TrustLevel.FAILED
        assert tok.can_fund() is False

    # 3. Missing V3 contract configuration -> Sepolia returns 503; Anvil stays unconfigured & non-fundable
    missing_sep_v3 = Settings(
        chain_id=CHAIN_ID_ANVIL,
        escrow_v3_contract_address=None,
        anvil_escrow_v3_contract_address=None,
        sepolia_escrow_v3_contract_address=None,
        sepolia_web3_rpc_url="https://sepolia.example/rpc",
        sepolia_usdc_contract_address=SEPOLIA_USDC_OFFICIAL,
        sepolia_usdt_contract_address=SEPOLIA_USDT,
        sepolia_treasury_address=SEPOLIA_TREASURY,
    )
    reg_missing_v3 = TokenRegistry(settings=missing_sep_v3)
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: missing_sep_v3)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg_missing_v3)

    r_sep_503 = await client.get("/api/v1/escrow/tokens?chain_id=11155111", headers={"Authorization": f"Bearer {user_token}"})
    assert r_sep_503.status_code == 503

    r_anv_unconf = await client.get("/api/v1/escrow/tokens?chain_id=31337", headers={"Authorization": f"Bearer {user_token}"})
    assert r_anv_unconf.status_code == 200
    assert r_anv_unconf.json()["v3_contract_address"] is None
    assert all(t["can_fund"] is False and t["on_chain_allowed"] is False for t in r_anv_unconf.json()["tokens"])

    # 4. Incorrect V3 contract address (empty bytecode) -> FAILED & non-fundable
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: settings)
    bad_code_w3 = _build_mock_web3_for_chain(
        chain_id=CHAIN_ID_ANVIL,
        v3_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        allowed_tokens={ETH_SENTINEL_ADDRESS, ANVIL_USDC, ANVIL_USDT},
        v3_bytecode=b"",
    )
    reg_bad_v3 = TokenRegistry(settings=settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg_bad_v3)
    monkeypatch.setattr("app.core.token_registry.get_web3", lambda *a, **kw: bad_code_w3)

    r_bad_v3 = await client.get("/api/v1/escrow/tokens?chain_id=31337", headers={"Authorization": f"Bearer {user_token}"})
    assert r_bad_v3.status_code == 200
    assert all(t["trust_level"] == "FAILED" and t["can_fund"] is False for t in r_bad_v3.json()["tokens"])

    # 5. Token omitted from on-chain allowlist (USDC excluded) -> USDC FAILED, ETH & USDT VERIFIED
    partial_w3 = _build_mock_web3_for_chain(
        chain_id=CHAIN_ID_ANVIL,
        v3_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        allowed_tokens={ETH_SENTINEL_ADDRESS, ANVIL_USDT},
        decimals_by_token={ANVIL_USDC: 6, ANVIL_USDT: 6},
    )
    reg_partial = TokenRegistry(settings=settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg_partial)
    monkeypatch.setattr("app.core.token_registry.get_web3", lambda *a, **kw: partial_w3)

    r_partial = await client.get("/api/v1/escrow/tokens?chain_id=31337", headers={"Authorization": f"Bearer {user_token}"})
    assert r_partial.status_code == 200
    by_sym = {t["symbol"]: t for t in r_partial.json()["tokens"]}
    assert by_sym["ETH"]["can_fund"] is True and by_sym["ETH"]["trust_level"] == "VERIFIED"
    assert by_sym["USDT"]["can_fund"] is True and by_sym["USDT"]["trust_level"] == "VERIFIED"
    assert by_sym["USDC"]["can_fund"] is False
    assert by_sym["USDC"]["on_chain_allowed"] is False
    assert by_sym["USDC"]["trust_level"] == "FAILED"


@pytest.mark.asyncio
async def test_cold_tokens_single_flight_concurrency_ttl_expiry_and_chain_isolation(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Concurrent cold requests deduplicate RPC checks, TTL expiration refreshes state, and chains stay isolated."""
    import concurrent.futures
    import threading

    settings = _verified_registry_settings(chain_id=CHAIN_ID_ANVIL)
    allowlist_calls: list[str] = []
    mock_anvil_w3 = _build_mock_web3_for_chain(
        chain_id=CHAIN_ID_ANVIL,
        v3_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        allowed_tokens={ETH_SENTINEL_ADDRESS, ANVIL_USDC, ANVIL_USDT},
        decimals_by_token={ANVIL_USDC: 6, ANVIL_USDT: 6},
        on_allowlist_call=allowlist_calls,
    )
    reg = TokenRegistry(settings=settings)

    barrier = threading.Barrier(4)

    def _worker():
        barrier.wait(timeout=5)
        return reg.verify_chain_tokens_if_needed(
            CHAIN_ID_ANVIL,
            w3=mock_anvil_w3,
            v3_escrow_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _worker(), range(4)))

    assert len(results) == 4
    # Single-flight lock ensures allowlist checks run ONCE per token (3 calls total), not 4 * 3 = 12.
    assert len(allowlist_calls) == 3
    # Chain 11155111 must remain untouched (CONFIGURED) when verifying 31337.
    assert reg.get_token(CHAIN_ID_SEPOLIA, "ETH").trust_level == TrustLevel.CONFIGURED

    # Cache expiration & refresh: TTL=0 triggers re-verification on next API call
    ttl_zero_settings = settings.model_copy(update={"token_verification_ttl_seconds": 0})
    reg.settings = ttl_zero_settings
    allowlist_calls.clear()
    monkeypatch.setattr("app.services.escrow_service.get_settings", lambda: ttl_zero_settings)
    monkeypatch.setattr("app.services.escrow_service.get_token_registry", lambda: reg)
    monkeypatch.setattr("app.core.token_registry.get_web3", lambda *a, **kw: mock_anvil_w3)

    user_token, _ = await _register_and_login(
        client,
        db_session,
        email=f"cold_ttl_{uuid.uuid4().hex[:6]}@test.com",
        role=UserRole.SELLER,
    )
    resp = await client.get(
        "/api/v1/escrow/tokens?chain_id=31337",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 200
    # Wait: with TTL=0, GET re-verified all 3 tokens and returned them (and ETH/USDC/USDT ran 3 allowlist checks).
    assert len(allowlist_calls) == 3
    # Transient failure recovery after cooldown
    reg_recover = TokenRegistry(settings=settings)
    dead_w3 = _build_mock_web3_for_chain(
        chain_id=CHAIN_ID_ANVIL,
        v3_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        allowed_tokens=set(),
        connected=False,
    )
    reg_recover.verify_chain_tokens_if_needed(CHAIN_ID_ANVIL, w3=dead_w3)
    assert reg_recover.get_token(CHAIN_ID_ANVIL, "ETH").trust_level == TrustLevel.FAILED
    reg_recover.verify_chain_tokens_if_needed(
        CHAIN_ID_ANVIL,
        w3=mock_anvil_w3,
        failure_retry_seconds=0.0,
    )
    assert reg_recover.get_token(CHAIN_ID_ANVIL, "ETH").trust_level == TrustLevel.VERIFIED
    assert reg_recover.get_token(CHAIN_ID_ANVIL, "ETH").can_fund() is True

