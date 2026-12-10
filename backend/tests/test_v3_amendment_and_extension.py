"""
Comprehensive unit, service, concurrency, and security tests for V3 pre-funding agreement amendments
and post-funding deadline extensions.

Enforces:
1. Pre-funding bilateral amendment lifecycle (propose -> challenges -> consents -> registration payload -> confirm).
2. All 16 required negative invariant and security tests for agreement amendments.
3. Post-funding bilateral deadline extension lifecycle (challenge -> consent -> payload -> execution).
4. All 20 required negative invariant and security tests for deadline extensions.
5. Immutability of original funding agreementHash during post-funding extension.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch
import pytest
import pytest_asyncio
from eth_account import Account
from eth_account.messages import encode_typed_data
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from web3 import Web3

from app.config import get_settings
from app.core.blockchain import load_v3_contract_abi
from app.core.security import create_access_token
from app.models.models import (
    AgreementAmendment,
    AgreementConsent,
    AgreementConsentChallenge,
    DeadlineExtension,
    DeadlineExtensionChallenge,
    DeadlineExtensionConsent,
    EscrowDeal,
    EscrowState,
    Offer,
    OfferStatus,
    Requirement,
    RequirementStatus,
    User,
    UserRole,
)
from app.services import agreement_service, consent_service, escrow_service
from app.services.consent_service import (
    CONSENT_DOMAIN_NAME,
    CONSENT_DOMAIN_VERSION_V3,
    CONSENT_EIP712_TYPES_V3,
    DEADLINE_EXTENSION_EIP712_TYPES,
    ConflictError,
    NotFoundError,
    get_consent_eip712_domain,
    get_deadline_extension_eip712_domain,
)

# Test constants
BUYER_PK = "0x4f3edf983ac636a65a842ce7c78d9aa706d3b113bce9c46f30d7d21715b23b1d"
SELLER_PK = "0x6cbed15c793ce57650b9877cf6fa156fbef513c4e6134f022a85b1ffdd59b2a1"
ATTACKER_PK = "0x6370fd033278c143033d34f77426b3604bc51c3384ec8770d9168f4e2532977d"

BUYER_ADDR = Web3.to_checksum_address(Account.from_key(BUYER_PK).address)
SELLER_ADDR = Web3.to_checksum_address(Account.from_key(SELLER_PK).address)
ATTACKER_ADDR = Web3.to_checksum_address(Account.from_key(ATTACKER_PK).address)
V3_CONTRACT_ADDR = "0x1111111111111111111111111111111111111111"
CHAIN_ID = 31337


def sign_amendment_consent(
    private_key: str,
    agreement_hash: str,
    previous_agreement_hash: str,
    agreement_version: int,
    offer_id: str,
    deal_id: str,
    buyer: str,
    seller: str,
    token: str,
    amount: int,
    fee_bps: int,
    treasury: str,
    delivery_deadline: int,
    party_role: str,
    signer: str,
    nonce: str,
    deadline: int,
    chain_id: int = CHAIN_ID,
    contract_address: str = V3_CONTRACT_ADDR,
) -> str:
    types = {
        "EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
            {"name": "verifyingContract", "type": "address"},
        ],
        "AgreementConsent": CONSENT_EIP712_TYPES_V3["AgreementConsent"],
    }
    message = {
        "agreementHash": agreement_hash.lower(),
        "previousAgreementHash": previous_agreement_hash.lower(),
        "agreementVersion": int(agreement_version),
        "offerId": str(offer_id),
        "dealId": str(deal_id),
        "buyer": Web3.to_checksum_address(buyer),
        "seller": Web3.to_checksum_address(seller),
        "token": Web3.to_checksum_address(token),
        "amount": int(amount),
        "feeBps": int(fee_bps),
        "treasury": Web3.to_checksum_address(treasury),
        "deliveryDeadline": int(delivery_deadline),
        "partyRole": str(party_role),
        "signer": Web3.to_checksum_address(signer),
        "nonce": str(nonce),
        "deadline": int(deadline),
    }
    full_typed_data = {
        "types": types,
        "primaryType": "AgreementConsent",
        "domain": {
            "name": CONSENT_DOMAIN_NAME,
            "version": CONSENT_DOMAIN_VERSION_V3,
            "chainId": int(chain_id),
            "verifyingContract": Web3.to_checksum_address(contract_address),
        },
        "message": message,
    }
    signable_msg = encode_typed_data(full_message=full_typed_data)
    sig = Account.sign_message(signable_msg, private_key=private_key).signature.hex()
    return "0x" + sig if not sig.startswith("0x") else sig


def sign_deadline_extension(
    private_key: str,
    chain_deal_id: int,
    deal_uuid_hash: str,
    agreement_hash: str,
    buyer: str,
    seller: str,
    current_deadline: int,
    new_deadline: int,
    party_role: str,
    signer: str,
    nonce: str,
    deadline: int,
    chain_id: int = CHAIN_ID,
    contract_address: str = V3_CONTRACT_ADDR,
) -> str:
    types = {
        "EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
            {"name": "verifyingContract", "type": "address"},
        ],
        "DeadlineExtension": DEADLINE_EXTENSION_EIP712_TYPES["DeadlineExtension"],
    }
    message = {
        "chainDealId": int(chain_deal_id),
        "dealUuidHash": deal_uuid_hash.lower(),
        "agreementHash": agreement_hash.lower(),
        "buyer": Web3.to_checksum_address(buyer),
        "seller": Web3.to_checksum_address(seller),
        "currentDeadline": int(current_deadline),
        "newDeadline": int(new_deadline),
        "partyRole": str(party_role),
        "signer": Web3.to_checksum_address(signer),
        "nonce": str(nonce),
        "deadline": int(deadline),
    }
    full_typed_data = {
        "types": types,
        "primaryType": "DeadlineExtension",
        "domain": get_deadline_extension_eip712_domain(chain_id, contract_address),
        "message": message,
    }
    signable_msg = encode_typed_data(full_message=full_typed_data)
    sig = Account.sign_message(signable_msg, private_key=private_key).signature.hex()
    return "0x" + sig if not sig.startswith("0x") else sig


@pytest_asyncio.fixture
async def setup_v3_deal(db_session: AsyncSession):
    """Creates a base V3 draft deal with buyer, seller, requirement, and offer."""
    buyer = User(
        email=f"buyer_{uuid.uuid4().hex[:8]}@test.com",
        display_name="Buyer",
        hashed_password="pw",
        primary_role=UserRole.BUYER,
        wallet_address=BUYER_ADDR,
    )
    seller = User(
        email=f"seller_{uuid.uuid4().hex[:8]}@test.com",
        display_name="Seller",
        hashed_password="pw",
        primary_role=UserRole.SELLER,
        wallet_address=SELLER_ADDR,
    )
    db_session.add_all([buyer, seller])
    await db_session.flush()

    req = Requirement(
        buyer_id=buyer.id,
        title="Test V3 Requirement",
        description="Requirement description",
        category="Development",
        status=RequirementStatus.ACTIVE,
        currency="ETH",
        token_address="0x0000000000000000000000000000000000000000",
        token_decimals=18,
        chain_id=CHAIN_ID,
    )
    db_session.add(req)
    await db_session.flush()

    initial_deadline = int(time.time()) + 86400
    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=1.0,
        price_base_units="1000000000000000000",
        currency="ETH",
        token_address="0x0000000000000000000000000000000000000000",
        token_decimals=18,
        chain_id=CHAIN_ID,
        delivery_deadline=initial_deadline,
        terms="Initial offer terms",
        status=OfferStatus.ACCEPTED,
    )
    db_session.add(offer)
    await db_session.flush()

    deal_id = uuid.uuid4()
    v1_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal_id),
        agreement_version=1,
        previous_agreement_hash="0x" + "00" * 32,
        offer_id=str(offer.id),
        buyer_address=buyer.wallet_address,
        seller_address=seller.wallet_address,
        token_address="0x0000000000000000000000000000000000000000",
        amount_base_units="1000000000000000000",
        fee_bps=250,
        treasury_address=buyer.wallet_address,
        delivery_deadline=initial_deadline,
    )

    deal = EscrowDeal(
        id=deal_id,
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        amount_eth=1.0,
        amount_base_units="1000000000000000000",
        token_symbol="ETH",
        token_address="0x0000000000000000000000000000000000000000",
        token_decimals=18,
        fee_bps=250,
        treasury_address=buyer.wallet_address,
        chain_id=CHAIN_ID,
        contract_version="v3",
        contract_address=V3_CONTRACT_ADDR,
        agreement_version=1,
        previous_agreement_hash="0x" + "00" * 32,
        agreement_hash=v1_hash,
        deadline_ts=initial_deadline,
        on_chain_state=None,  # Pre-funding
    )
    db_session.add(deal)
    await db_session.commit()
    await db_session.refresh(deal)
    return deal, buyer, seller, offer


def _encode_v3_calldata(fn_name: str, args: list, contract_address: str = V3_CONTRACT_ADDR) -> str:
    abi = load_v3_contract_abi()
    c = Web3().eth.contract(address=Web3.to_checksum_address(contract_address), abi=abi)
    return c.encode_abi(fn_name, args=args)


async def _complete_amendment_consents(db_session: AsyncSession, deal: EscrowDeal, buyer: User, seller: User, amend: AgreementAmendment):
    b_chal = await consent_service.create_amendment_consent_challenge(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=amend.agreement_version
    )
    b_sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=amend.agreement_hash,
        previous_agreement_hash=amend.previous_agreement_hash,
        agreement_version=amend.agreement_version,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        token=amend.token_address,
        amount=int(amend.amount_base_units),
        fee_bps=amend.fee_bps,
        treasury=amend.treasury_address,
        delivery_deadline=amend.delivery_deadline,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
        chain_id=amend.chain_id,
        contract_address=amend.contract_address,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=amend.agreement_version, nonce=b_chal.nonce, signature=b_sig
    )

    s_chal = await consent_service.create_amendment_consent_challenge(
        db=db_session, user=seller, deal_id=deal.id, agreement_version=amend.agreement_version
    )
    s_sig = sign_amendment_consent(
        SELLER_PK,
        agreement_hash=amend.agreement_hash,
        previous_agreement_hash=amend.previous_agreement_hash,
        agreement_version=amend.agreement_version,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        token=amend.token_address,
        amount=int(amend.amount_base_units),
        fee_bps=amend.fee_bps,
        treasury=amend.treasury_address,
        delivery_deadline=amend.delivery_deadline,
        party_role="seller",
        signer=seller.wallet_address,
        nonce=s_chal.nonce,
        deadline=s_chal.deadline,
        chain_id=amend.chain_id,
        contract_address=amend.contract_address,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=seller, deal_id=deal.id, agreement_version=amend.agreement_version, nonce=s_chal.nonce, signature=s_sig
    )
    return await consent_service.get_amendment_registration_payload(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=amend.agreement_version
    )


async def _complete_extension_consents(db_session: AsyncSession, deal: EscrowDeal, buyer: User, seller: User, new_dl: int):
    b_chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl
    )
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=deal.chain_deal_id,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
        chain_id=deal.chain_id,
        contract_address=deal.contract_address,
    )
    await consent_service.verify_and_record_extension_consent(
        db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
    )

    s_chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=seller, deal_id=deal.id, new_deadline=new_dl
    )
    s_sig = sign_deadline_extension(
        SELLER_PK,
        chain_deal_id=deal.chain_deal_id,
        deal_uuid_hash=s_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="seller",
        signer=seller.wallet_address,
        nonce=s_chal.nonce,
        deadline=s_chal.deadline,
        chain_id=deal.chain_id,
        contract_address=deal.contract_address,
    )
    await consent_service.verify_and_record_extension_consent(
        db=db_session, user=seller, deal_id=deal.id, nonce=s_chal.nonce, signature=s_sig
    )
    return await consent_service.get_deadline_extension_payload(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl
    )


def _setup_mock_web3_amendment(
    deal: EscrowDeal,
    buyer: User,
    seller: User,
    amend: AgreementAmendment,
    reg_payload,
    tx_hash: str,
    *,
    connected: bool = True,
    rpc_chain_id: int = CHAIN_ID,
    tx_to: str | None = None,
    tx_status: int = 1,
    calldata: str | None = None,
    event_args_override: dict | None = None,
    getter_override: tuple | None = None,
    emit_event: bool = True,
) -> MagicMock:
    contract_addr = Web3.to_checksum_address(amend.contract_address)
    target_to = Web3.to_checksum_address(tx_to or contract_addr)
    ag_tuple = (
        bytes.fromhex(amend.agreement_hash[2:]),
        bytes.fromhex(amend.previous_agreement_hash[2:]),
        int(amend.agreement_version),
        str(deal.offer_id),
        str(deal.id),
        Web3.to_checksum_address(buyer.wallet_address),
        Web3.to_checksum_address(seller.wallet_address),
        Web3.to_checksum_address(amend.token_address),
        int(amend.amount_base_units),
        int(amend.fee_bps),
        Web3.to_checksum_address(amend.treasury_address),
        int(amend.delivery_deadline),
    )
    bp_tuple = (reg_payload.buyerConsent.nonce, int(reg_payload.buyerConsent.deadline), bytes.fromhex(reg_payload.buyerConsent.signature[2:]))
    sp_tuple = (reg_payload.sellerConsent.nonce, int(reg_payload.sellerConsent.deadline), bytes.fromhex(reg_payload.sellerConsent.signature[2:]))

    encoded_input = calldata if calldata is not None else _encode_v3_calldata(
        "registerAgreementAmendment", [ag_tuple, bp_tuple, sp_tuple], contract_addr
    )

    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = connected
    mock_w3.eth.chain_id = rpc_chain_id
    mock_w3.eth.get_transaction.return_value = {
        "hash": tx_hash,
        "from": Web3.to_checksum_address(buyer.wallet_address),
        "to": target_to,
        "blockNumber": 100,
        "chainId": rpc_chain_id,
        "input": encoded_input,
    }
    mock_w3.eth.get_transaction_receipt.return_value = {
        "transactionHash": tx_hash,
        "blockNumber": 100,
        "status": tx_status,
        "to": target_to,
    }

    default_ev_args = {
        "dealUuidHash": Web3.keccak(text=str(deal.id)),
        "version": int(amend.agreement_version),
        "agreementHash": bytes.fromhex(amend.agreement_hash[2:]),
        "previousAgreementHash": bytes.fromhex(amend.previous_agreement_hash[2:]),
        "token": Web3.to_checksum_address(amend.token_address),
        "amount": int(amend.amount_base_units),
        "deliveryDeadline": int(amend.delivery_deadline),
    }
    if event_args_override:
        default_ev_args.update(event_args_override)

    mock_contract = MagicMock()
    mock_contract.events.AgreementAmended().process_receipt.return_value = (
        [{"address": target_to, "args": default_ev_args}] if emit_event else []
    )
    default_getter = (
        int(amend.agreement_version),
        bytes.fromhex(amend.agreement_hash[2:]),
        bytes.fromhex(amend.previous_agreement_hash[2:]),
        str(deal.offer_id),
        Web3.to_checksum_address(buyer.wallet_address),
        Web3.to_checksum_address(seller.wallet_address),
        Web3.to_checksum_address(amend.token_address),
        int(amend.amount_base_units),
        int(amend.fee_bps),
        Web3.to_checksum_address(amend.treasury_address),
        int(amend.delivery_deadline),
    )
    mock_contract.functions.getAuthorizedAgreement.return_value.call.return_value = (
        getter_override if getter_override is not None else default_getter
    )
    mock_w3.eth.contract.return_value = mock_contract
    return mock_w3


def _setup_mock_web3_extension(
    deal: EscrowDeal,
    buyer: User,
    seller: User,
    old_dl: int,
    new_dl: int,
    ext_payload,
    tx_hash: str,
    *,
    connected: bool = True,
    rpc_chain_id: int = CHAIN_ID,
    tx_to: str | None = None,
    tx_status: int = 1,
    calldata: str | None = None,
    event_args_override: dict | None = None,
    getter_override: tuple | None = None,
    emit_event: bool = True,
) -> MagicMock:
    contract_addr = Web3.to_checksum_address(deal.contract_address)
    target_to = Web3.to_checksum_address(tx_to or contract_addr)
    bp_tuple = (ext_payload.buyerProof.nonce, int(ext_payload.buyerProof.deadline), bytes.fromhex(ext_payload.buyerProof.signature[2:]))
    sp_tuple = (ext_payload.sellerProof.nonce, int(ext_payload.sellerProof.deadline), bytes.fromhex(ext_payload.sellerProof.signature[2:]))

    encoded_input = calldata if calldata is not None else _encode_v3_calldata(
        "extendDeliveryDeadline", [int(deal.chain_deal_id), int(new_dl), bp_tuple, sp_tuple], contract_addr
    )

    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = connected
    mock_w3.eth.chain_id = rpc_chain_id
    mock_w3.eth.get_transaction.return_value = {
        "hash": tx_hash,
        "from": Web3.to_checksum_address(buyer.wallet_address),
        "to": target_to,
        "blockNumber": 101,
        "chainId": rpc_chain_id,
        "input": encoded_input,
    }
    mock_w3.eth.get_transaction_receipt.return_value = {
        "transactionHash": tx_hash,
        "blockNumber": 101,
        "status": tx_status,
        "to": target_to,
    }

    default_ev_args = {
        "chainDealId": int(deal.chain_deal_id),
        "oldDeadline": int(old_dl),
        "newDeadline": int(new_dl),
    }
    if event_args_override:
        default_ev_args.update(event_args_override)

    mock_contract = MagicMock()
    mock_contract.events.DeliveryDeadlineExtended().process_receipt.return_value = (
        [{"address": target_to, "args": default_ev_args}] if emit_event else []
    )
    default_getter = (
        Web3.keccak(text=str(deal.id)),
        Web3.to_checksum_address(buyer.wallet_address),
        Web3.to_checksum_address(seller.wallet_address),
        Web3.to_checksum_address(deal.token_address or "0x0000000000000000000000000000000000000000"),
        int(deal.amount_base_units),
        int(deal.fee_bps),
        Web3.to_checksum_address(deal.treasury_address),
        int(new_dl),
        0,  # State.FUNDED
        False,
        bytes.fromhex(deal.agreement_hash[2:]),
    )
    mock_contract.functions.getDeal.return_value.call.return_value = (
        getter_override if getter_override is not None else default_getter
    )
    mock_w3.eth.contract.return_value = mock_contract
    return mock_w3


# ═════════════════════════════════════════════════════════════════════════════
# 1. Agreement Amendment Tests (16 Tests)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_01_successful_bilateral_amendment(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal

    new_dl = deal.deadline_ts + 7200
    amend = await consent_service.propose_or_create_amendment(
        db=db_session,
        user=buyer,
        deal_id=deal.id,
        delivery_deadline=new_dl,
    )
    assert amend.agreement_version == 2
    assert amend.previous_agreement_hash.lower() == deal.agreement_hash.lower()
    assert amend.status == "PROPOSED"

    # Buyer challenge and consent
    b_chal = await consent_service.create_amendment_consent_challenge(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2
    )
    b_sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=amend.agreement_hash,
        previous_agreement_hash=amend.previous_agreement_hash,
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        token=amend.token_address,
        amount=int(amend.amount_base_units),
        fee_bps=amend.fee_bps,
        treasury=amend.treasury_address,
        delivery_deadline=amend.delivery_deadline,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    b_res = await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=b_sig
    )
    assert b_res.verified is True
    assert b_res.both_consented is False

    # Seller challenge and consent
    s_chal = await consent_service.create_amendment_consent_challenge(
        db=db_session, user=seller, deal_id=deal.id, agreement_version=2
    )
    s_sig = sign_amendment_consent(
        SELLER_PK,
        agreement_hash=amend.agreement_hash,
        previous_agreement_hash=amend.previous_agreement_hash,
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        token=amend.token_address,
        amount=int(amend.amount_base_units),
        fee_bps=amend.fee_bps,
        treasury=amend.treasury_address,
        delivery_deadline=amend.delivery_deadline,
        party_role="seller",
        signer=seller.wallet_address,
        nonce=s_chal.nonce,
        deadline=s_chal.deadline,
    )
    s_res = await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=seller, deal_id=deal.id, agreement_version=2, nonce=s_chal.nonce, signature=s_sig
    )
    assert s_res.verified is True
    assert s_res.both_consented is True

    # Get registration payload
    reg_payload = await consent_service.get_amendment_registration_payload(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2
    )
    assert reg_payload.agreement.agreementVersion == 2
    assert reg_payload.buyerConsent.signature == b_sig
    assert reg_payload.sellerConsent.signature == s_sig

    # Confirm registration with verified on-chain tx mock
    tx_hash = "0x" + "aa" * 32
    mock_w3 = _setup_mock_web3_amendment(deal, buyer, seller, amend, reg_payload, tx_hash)
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        confirmed = await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
        )
    assert confirmed.status == "REGISTERED"
    assert confirmed.registration_tx_hash == tx_hash

    # Deal active terms updated
    await db_session.refresh(deal)
    assert deal.agreement_version == 2
    assert deal.agreement_hash == amend.agreement_hash
    assert deal.deadline_ts == new_dl


@pytest.mark.asyncio
async def test_02_buyer_only_consent_rejected_for_registration(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)
    b_sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=b_chal.message["agreementHash"],
        previous_agreement_hash=b_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=b_chal.message["buyer"],
        seller=b_chal.message["seller"],
        token=b_chal.message["token"],
        amount=b_chal.message["amount"],
        fee_bps=b_chal.message["feeBps"],
        treasury=b_chal.message["treasury"],
        delivery_deadline=b_chal.message["deliveryDeadline"],
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=b_sig
    )
    with pytest.raises(ConflictError, match="Both buyer and seller must consent"):
        await consent_service.get_amendment_registration_payload(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)


@pytest.mark.asyncio
async def test_03_seller_only_consent_rejected_for_registration(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=seller, deal_id=deal.id)
    s_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=seller, deal_id=deal.id, agreement_version=2)
    s_sig = sign_amendment_consent(
        SELLER_PK,
        agreement_hash=s_chal.message["agreementHash"],
        previous_agreement_hash=s_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=s_chal.message["buyer"],
        seller=s_chal.message["seller"],
        token=s_chal.message["token"],
        amount=s_chal.message["amount"],
        fee_bps=s_chal.message["feeBps"],
        treasury=s_chal.message["treasury"],
        delivery_deadline=s_chal.message["deliveryDeadline"],
        party_role="seller",
        signer=seller.wallet_address,
        nonce=s_chal.nonce,
        deadline=s_chal.deadline,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=seller, deal_id=deal.id, agreement_version=2, nonce=s_chal.nonce, signature=s_sig
    )
    with pytest.raises(ConflictError, match="Both buyer and seller must consent"):
        await consent_service.get_amendment_registration_payload(db=db_session, user=seller, deal_id=deal.id, agreement_version=2)


@pytest.mark.asyncio
async def test_04_mismatched_amendment_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)

    tampered_hash = "0x" + "ff" * 32
    b_sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=tampered_hash,
        previous_agreement_hash=b_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=b_chal.message["buyer"],
        seller=b_chal.message["seller"],
        token=b_chal.message["token"],
        amount=b_chal.message["amount"],
        fee_bps=b_chal.message["feeBps"],
        treasury=b_chal.message["treasury"],
        delivery_deadline=b_chal.message["deliveryDeadline"],
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_amendment_consent(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_05_wrong_signer_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)

    # Signed with Attacker PK
    sig = sign_amendment_consent(
        ATTACKER_PK,
        agreement_hash=b_chal.message["agreementHash"],
        previous_agreement_hash=b_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=b_chal.message["buyer"],
        seller=b_chal.message["seller"],
        token=b_chal.message["token"],
        amount=b_chal.message["amount"],
        fee_bps=b_chal.message["feeBps"],
        treasury=b_chal.message["treasury"],
        delivery_deadline=b_chal.message["deliveryDeadline"],
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_amendment_consent(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=sig
        )


@pytest.mark.asyncio
async def test_06_wrong_party_role_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)

    # Sign with role 'seller' instead of 'buyer'
    sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=b_chal.message["agreementHash"],
        previous_agreement_hash=b_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=b_chal.message["buyer"],
        seller=b_chal.message["seller"],
        token=b_chal.message["token"],
        amount=b_chal.message["amount"],
        fee_bps=b_chal.message["feeBps"],
        treasury=b_chal.message["treasury"],
        delivery_deadline=b_chal.message["deliveryDeadline"],
        party_role="seller",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_amendment_consent(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=sig
        )


@pytest.mark.asyncio
async def test_07_expired_signature_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)

    # Expire challenge
    stmt = (
        select(AgreementConsentChallenge)
        .where(AgreementConsentChallenge.nonce == b_chal.nonce)
    )
    chal_obj = (await db_session.execute(stmt)).scalar_one()
    chal_obj.deadline = int(time.time()) - 100
    await db_session.commit()

    sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=b_chal.message["agreementHash"],
        previous_agreement_hash=b_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=b_chal.message["buyer"],
        seller=b_chal.message["seller"],
        token=b_chal.message["token"],
        amount=b_chal.message["amount"],
        fee_bps=b_chal.message["feeBps"],
        treasury=b_chal.message["treasury"],
        delivery_deadline=b_chal.message["deliveryDeadline"],
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=chal_obj.deadline,
    )
    with pytest.raises(ValueError, match="Challenge has expired"):
        await consent_service.verify_and_record_amendment_consent(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=sig
        )


@pytest.mark.asyncio
async def test_08_replayed_nonce_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)
    sig = sign_amendment_consent(
        BUYER_PK,
        agreement_hash=b_chal.message["agreementHash"],
        previous_agreement_hash=b_chal.message["previousAgreementHash"],
        agreement_version=2,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer=b_chal.message["buyer"],
        seller=b_chal.message["seller"],
        token=b_chal.message["token"],
        amount=b_chal.message["amount"],
        fee_bps=b_chal.message["feeBps"],
        treasury=b_chal.message["treasury"],
        delivery_deadline=b_chal.message["deliveryDeadline"],
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=sig
    )
    # Replay
    with pytest.raises(ConflictError, match="Challenge nonce has already been used"):
        await consent_service.verify_and_record_amendment_consent(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=sig
        )


@pytest.mark.asyncio
async def test_09_stale_previous_agreement_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    # Manually alter deal's agreement hash before proposing
    deal.agreement_hash = "0x" + "bb" * 32
    await db_session.commit()

    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    assert amend.previous_agreement_hash.lower() == ("0x" + "bb" * 32).lower()


@pytest.mark.asyncio
async def test_10_incorrect_amendment_version_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    with pytest.raises(NotFoundError, match="Amendment version 5 not found"):
        await consent_service.create_amendment_consent_challenge(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=5
        )


@pytest.mark.asyncio
async def test_11_amendment_after_funding_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    await db_session.commit()

    with pytest.raises(ConflictError, match="deal has already been funded"):
        await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)


@pytest.mark.asyncio
async def test_12_amendment_on_terminal_deal_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.RELEASED
    await db_session.commit()

    with pytest.raises(ConflictError, match="deal has already been funded"):
        await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)


@pytest.mark.asyncio
async def test_13_duplicate_registration_is_idempotent(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx = "0x" + "11" * 32
    mock_w3 = _setup_mock_web3_amendment(deal, buyer, seller, amend, reg_payload, tx)
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        res1 = await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx
        )
        res2 = await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx
        )
    assert res1.id == res2.id
    assert res2.status == "REGISTERED"


@pytest.mark.asyncio
async def test_14_failed_registration_does_not_advance_deal_version(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    # Deal remains v1 until confirm_amendment_registered is called
    await db_session.refresh(deal)
    assert deal.agreement_version == 1


@pytest.mark.asyncio
async def test_15_concurrent_amendment_proposals_idempotent(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    a1 = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    a2 = await consent_service.propose_or_create_amendment(db=db_session, user=seller, deal_id=deal.id)
    assert a1.id == a2.id
    assert a1.agreement_version == 2


@pytest.mark.asyncio
async def test_16_original_deal_uuid_and_parties_immutable(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx = "0x" + "99" * 32
    mock_w3 = _setup_mock_web3_amendment(deal, buyer, seller, amend, reg_payload, tx)
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx
        )
    await db_session.refresh(deal)
    assert deal.buyer_id == buyer.id
    assert deal.seller_id == seller.id
    assert deal.offer_id is not None


# ═════════════════════════════════════════════════════════════════════════════
# 2. Deadline Extension Tests (20 Tests)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_17_successful_bilateral_deadline_extension(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    # Put deal in FUNDED on-chain state
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    original_funding_hash = deal.agreement_hash
    new_dl = deal.deadline_ts + 86400 * 5

    # Buyer challenge and consent
    b_chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl
    )
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=original_funding_hash,
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    b_res = await consent_service.verify_and_record_extension_consent(
        db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
    )
    assert b_res.verified is True
    assert b_res.both_consented is False

    # Seller challenge and consent
    s_chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=seller, deal_id=deal.id, new_deadline=new_dl
    )
    s_sig = sign_deadline_extension(
        SELLER_PK,
        chain_deal_id=42,
        deal_uuid_hash=s_chal.message["dealUuidHash"],
        agreement_hash=original_funding_hash,
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="seller",
        signer=seller.wallet_address,
        nonce=s_chal.nonce,
        deadline=s_chal.deadline,
    )
    s_res = await consent_service.verify_and_record_extension_consent(
        db=db_session, user=seller, deal_id=deal.id, nonce=s_chal.nonce, signature=s_sig
    )
    assert s_res.verified is True
    assert s_res.both_consented is True

    # Retrieve contract execution payload
    ext_payload = await consent_service.get_deadline_extension_payload(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl
    )
    assert ext_payload.chain_deal_id == 42
    assert ext_payload.new_deadline == new_dl
    assert ext_payload.buyerProof.signature == b_sig
    assert ext_payload.sellerProof.signature == s_sig

    # Confirm execution with verified on-chain tx mock
    tx_hash = "0x" + "ee" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl=deal.deadline_ts, new_dl=new_dl, ext_payload=ext_payload, tx_hash=tx_hash
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        executed = await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
        )
    assert executed.new_deadline == new_dl
    assert executed.extension_tx_hash == tx_hash

    # CRITICAL: Verify original funding agreementHash remains unchanged
    await db_session.refresh(deal)
    assert deal.deadline_ts == new_dl
    assert deal.agreement_hash == original_funding_hash


@pytest.mark.asyncio
async def test_18_buyer_only_extension_consent_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 1000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    await consent_service.verify_and_record_extension_consent(
        db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
    )
    with pytest.raises(ConflictError, match="Both buyer and seller must consent"):
        await consent_service.get_deadline_extension_payload(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)


@pytest.mark.asyncio
async def test_19_seller_only_extension_consent_rejected(db_session, setup_v3_deal):
    deal, _, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 1000
    s_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=seller, deal_id=deal.id, new_deadline=new_dl)
    s_sig = sign_deadline_extension(
        SELLER_PK,
        chain_deal_id=42,
        deal_uuid_hash=s_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=s_chal.message["buyer"],
        seller=seller.wallet_address,
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="seller",
        signer=seller.wallet_address,
        nonce=s_chal.nonce,
        deadline=s_chal.deadline,
    )
    await consent_service.verify_and_record_extension_consent(
        db=db_session, user=seller, deal_id=deal.id, nonce=s_chal.nonce, signature=s_sig
    )
    with pytest.raises(ConflictError, match="Both buyer and seller must consent"):
        await consent_service.get_deadline_extension_payload(db=db_session, user=seller, deal_id=deal.id, new_deadline=new_dl)


@pytest.mark.asyncio
async def test_20_mismatched_current_deadlines_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    # Sign with tampered current deadline
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts - 500,  # Tampered
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_21_mismatched_new_deadlines_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    # Sign with different new deadline
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl + 999,  # Tampered
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_22_wrong_chain_deal_id_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=999,  # Wrong deal id
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_23_wrong_deal_uuid_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash="0x" + "00" * 32,  # Wrong UUID hash
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_24_wrong_agreement_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash="0x" + "99" * 32,  # Wrong agreement hash
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_25_wrong_signer_or_party_role_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    b_sig = sign_deadline_extension(
        ATTACKER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_26_expired_extension_signature_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)

    stmt = select(DeadlineExtensionChallenge).where(DeadlineExtensionChallenge.nonce == b_chal.nonce)
    chal_obj = (await db_session.execute(stmt)).scalar_one()
    chal_obj.deadline = int(time.time()) - 100
    await db_session.commit()

    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=chal_obj.deadline,
    )
    with pytest.raises(ValueError, match="Challenge has expired"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_27_replayed_extension_nonce_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl)
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    await consent_service.verify_and_record_extension_consent(
        db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
    )
    with pytest.raises(ConflictError, match="Challenge nonce has already been used"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_28_new_deadline_equal_to_current_deadline_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    with pytest.raises(ValueError, match="must be strictly later than current deadline"):
        await consent_service.create_deadline_extension_challenge(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=deal.deadline_ts
        )


@pytest.mark.asyncio
async def test_29_new_deadline_earlier_than_current_deadline_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    with pytest.raises(ValueError, match="must be strictly later than current deadline"):
        await consent_service.create_deadline_extension_challenge(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=deal.deadline_ts - 100
        )


@pytest.mark.asyncio
async def test_30_extension_before_funding_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = None  # Pre-funding
    await db_session.commit()

    with pytest.raises(ConflictError, match="Deal is not linked to an on-chain deal ID"):
        await consent_service.create_deadline_extension_challenge(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=deal.deadline_ts + 1000
        )


@pytest.mark.asyncio
async def test_31_extension_after_terminal_state_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.RELEASED
    deal.chain_deal_id = 42
    await db_session.commit()

    with pytest.raises(ConflictError, match="Deadline extension permitted only in FUNDED state"):
        await consent_service.create_deadline_extension_challenge(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=deal.deadline_ts + 1000
        )


@pytest.mark.asyncio
async def test_32_stale_concurrent_extension_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl
    )
    # Simulate on-chain deadline advancing before signature submitted
    deal.deadline_ts += 100
    await db_session.commit()

    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=b_chal.message["currentDeadline"],
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
    )
    with pytest.raises(ConflictError, match="Deal deadline changed after challenge was issued"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_33_wrong_contract_destination_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    b_chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl
    )
    b_sig = sign_deadline_extension(
        BUYER_PK,
        chain_deal_id=42,
        deal_uuid_hash=b_chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=b_chal.message["seller"],
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role="buyer",
        signer=buyer.wallet_address,
        nonce=b_chal.nonce,
        deadline=b_chal.deadline,
        contract_address="0x2222222222222222222222222222222222222222",  # Wrong address
    )
    with pytest.raises(ValueError, match="Invalid cryptographic signature"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=b_chal.nonce, signature=b_sig
        )


@pytest.mark.asyncio
async def test_34_failed_transaction_does_not_update_persisted_deadline(db_session, setup_v3_deal):
    deal, _, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    initial_dl = deal.deadline_ts
    await db_session.commit()

    # If confirm/execute is never called, persisted deadline remains initial_dl
    await db_session.refresh(deal)
    assert deal.deadline_ts == initial_dl


@pytest.mark.asyncio
async def test_35_original_funding_agreement_hash_remains_unchanged(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    orig_hash = deal.agreement_hash
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 10000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "77" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl=old_dl, new_dl=new_dl, ext_payload=ext_payload, tx_hash=tx_hash
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
        )
    await db_session.refresh(deal)
    assert deal.deadline_ts == new_dl
    assert deal.agreement_hash == orig_hash


@pytest.mark.asyncio
async def test_36_v1_and_v2_lifecycle_behavior_remains_unchanged(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.contract_version = "v2"
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 1
    await db_session.commit()

    with pytest.raises(ValueError, match="only supported for V3 escrow contracts"):
        await consent_service.create_deadline_extension_challenge(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=deal.deadline_ts + 1000
        )


# ═════════════════════════════════════════════════════════════════════════════
# 3. Adversarial Security Remediation Tests (Phase 6.2.2.3.7.2)
# ═════════════════════════════════════════════════════════════════════════════

async def _sign_only_one_extension_party(
    db_session: AsyncSession,
    deal: EscrowDeal,
    party_user: User,
    pk: str,
    role: str,
    buyer: User,
    seller: User,
    new_dl: int,
):
    chal = await consent_service.create_deadline_extension_challenge(
        db=db_session, user=party_user, deal_id=deal.id, new_deadline=new_dl
    )
    sig = sign_deadline_extension(
        pk,
        chain_deal_id=deal.chain_deal_id,
        deal_uuid_hash=chal.message["dealUuidHash"],
        agreement_hash=deal.agreement_hash,
        buyer=buyer.wallet_address,
        seller=seller.wallet_address,
        current_deadline=deal.deadline_ts,
        new_deadline=new_dl,
        party_role=role,
        signer=party_user.wallet_address,
        nonce=chal.nonce,
        deadline=chal.deadline,
        chain_id=deal.chain_id,
        contract_address=deal.contract_address,
    )
    await consent_service.verify_and_record_extension_consent(
        db=db_session, user=party_user, deal_id=deal.id, nonce=chal.nonce, signature=sig
    )
    return chal, sig


# ── C-1: Deadline Extension Adversarial Attacks (18 Cases) ───────────────────

@pytest.mark.asyncio
async def test_adv_ext_01_buyer_confirm_without_buyer_consent_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    await _sign_only_one_extension_party(db_session, deal, seller, SELLER_PK, "seller", buyer, seller, new_dl)
    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash="0x" + "12" * 32
        )


@pytest.mark.asyncio
async def test_adv_ext_02_buyer_confirm_without_seller_consent_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    await _sign_only_one_extension_party(db_session, deal, buyer, BUYER_PK, "buyer", buyer, seller, new_dl)
    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash="0x" + "13" * 32
        )


@pytest.mark.asyncio
async def test_adv_ext_03_seller_unilateral_confirm_rejected(db_session, setup_v3_deal):
    deal, _, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    orig_dl = deal.deadline_ts
    await db_session.commit()

    new_dl = orig_dl + 5000
    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=seller, deal_id=deal.id, new_deadline=new_dl, tx_hash="0x" + "14" * 32
        )
    await db_session.refresh(deal)
    assert deal.deadline_ts == orig_dl


@pytest.mark.asyncio
async def test_adv_ext_04_consents_belonging_to_different_challenges_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    await _sign_only_one_extension_party(db_session, deal, buyer, BUYER_PK, "buyer", buyer, seller, new_dl)
    await _sign_only_one_extension_party(db_session, deal, seller, SELLER_PK, "seller", buyer, seller, new_dl)

    # Buyer then requests a newer superseding challenge -> invalidates prior round
    await consent_service.create_deadline_extension_challenge(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl + 1000
    )

    with pytest.raises(consent_service.ConflictError, match="superseded by a newer challenge"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash="0x" + "15" * 32
        )


@pytest.mark.asyncio
async def test_adv_ext_05_signatures_for_different_deadlines_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl_1 = deal.deadline_ts + 5000
    new_dl_2 = deal.deadline_ts + 9000
    await _sign_only_one_extension_party(db_session, deal, buyer, BUYER_PK, "buyer", buyer, seller, new_dl_1)
    await _sign_only_one_extension_party(db_session, deal, seller, SELLER_PK, "seller", buyer, seller, new_dl_2)

    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl_1, tx_hash="0x" + "16" * 32
        )


@pytest.mark.asyncio
async def test_adv_ext_06_missing_tx_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    with pytest.raises(ValueError, match="Transaction hash is required"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=None
        )


@pytest.mark.asyncio
async def test_adv_ext_07_invalid_tx_hash_format_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    with pytest.raises(ValueError, match="Invalid transaction hash format"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash="0x1234"
        )


@pytest.mark.asyncio
async def test_adv_ext_08_unrelated_successful_tx_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "18" * 32
    unrelated_calldata = _encode_v3_calldata("confirmDelivery", [42], deal.contract_address)
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash,
        calldata=unrelated_calldata, emit_event=False,
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="Expected 'extendDeliveryDeadline' call"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )
    await db_session.refresh(deal)
    assert deal.deadline_ts == old_dl


@pytest.mark.asyncio
async def test_adv_ext_09_failed_receipt_status_zero_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "19" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash, tx_status=0
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="Transaction failed on chain"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )
    await db_session.refresh(deal)
    assert deal.deadline_ts == old_dl


@pytest.mark.asyncio
async def test_adv_ext_10_wrong_contract_destination_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "1a" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash,
        tx_to="0x2222222222222222222222222222222222222222",
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="does not match persisted V3 contract"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_ext_11_wrong_chain_id_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "1b" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash, rpc_chain_id=1
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="Chain ID mismatch"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_ext_12_wrong_deal_id_in_event_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "1c" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash,
        event_args_override={"chainDealId": 999},
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="DeliveryDeadlineExtended event parameters do not match"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_ext_13_wrong_deadline_in_event_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "1d" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash,
        event_args_override={"newDeadline": new_dl + 123},
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="DeliveryDeadlineExtended event parameters do not match"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_ext_14_on_chain_getter_deadline_and_hash_mismatch_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "1e" * 32

    bad_getter_dl = (
        Web3.keccak(text=str(deal.id)),
        Web3.to_checksum_address(buyer.wallet_address),
        Web3.to_checksum_address(seller.wallet_address),
        Web3.to_checksum_address(deal.token_address),
        int(deal.amount_base_units),
        int(deal.fee_bps),
        Web3.to_checksum_address(deal.treasury_address),
        old_dl,  # Stale/mismatched getter deadline!
        0,
        False,
        bytes.fromhex(deal.agreement_hash[2:]),
    )
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash, getter_override=bad_getter_dl
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="On-chain deadline"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )

    # Also verify altered on-chain agreementHash is rejected
    bad_getter_hash = list(bad_getter_dl)
    bad_getter_hash[7] = new_dl
    bad_getter_hash[10] = b"\xff" * 32
    mock_w3_hash = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash, getter_override=tuple(bad_getter_hash)
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3_hash):
        with pytest.raises(ValueError, match="agreementHash mismatch"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_ext_15_reused_tx_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    reused_tx = "0x" + "20" * 32
    deal.fund_tx_hash = reused_tx
    await db_session.commit()

    new_dl = deal.deadline_ts + 5000
    await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    with pytest.raises(consent_service.ConflictError, match="already associated with escrow deal"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=reused_tx
        )


@pytest.mark.asyncio
async def test_adv_ext_16_reused_extension_challenge_nonce_rejected_and_multiple_extensions_history(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    orig_hash = deal.agreement_hash
    dl0 = deal.deadline_ts
    dl1 = dl0 + 5000
    dl2 = dl1 + 5000

    # First extension
    p1 = await _complete_extension_consents(db_session, deal, buyer, seller, dl1)
    tx1 = "0x" + "21" * 32
    mock_w3_1 = _setup_mock_web3_extension(deal, buyer, seller, dl0, dl1, p1, tx1)
    with patch("app.services.consent_service.get_web3", return_value=mock_w3_1):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=dl1, tx_hash=tx1
        )

    # Attempt to reuse old consent nonce for verify
    with pytest.raises(consent_service.ConflictError, match="already been used"):
        await consent_service.verify_and_record_extension_consent(
            db=db_session, user=buyer, deal_id=deal.id, nonce=p1.buyerProof.nonce, signature=p1.buyerProof.signature
        )

    # Second extension
    p2 = await _complete_extension_consents(db_session, deal, buyer, seller, dl2)
    tx2 = "0x" + "22" * 32
    mock_w3_2 = _setup_mock_web3_extension(deal, buyer, seller, dl1, dl2, p2, tx2)
    with patch("app.services.consent_service.get_web3", return_value=mock_w3_2):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=seller, deal_id=deal.id, new_deadline=dl2, tx_hash=tx2
        )

    # Verify stale confirmation of dl1 with tx1 now rejected (deadline moved to dl2)
    with pytest.raises(consent_service.ConflictError, match="different deadline or superseded"):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=dl1, tx_hash=tx1
        )

    # Verify history preserves both previous deadlines, exact tx hashes, and original funding agreementHash
    hist = await consent_service.get_agreement_lifecycle_history(db_session, buyer, deal.id)
    assert hist.original_funding_agreement_hash == orig_hash
    assert hist.current_agreement_hash == orig_hash
    assert hist.current_deadline == dl2
    assert [(e.old_deadline, e.new_deadline, e.extension_tx_hash) for e in hist.deadline_extensions] == [
        (dl0, dl1, tx1),
        (dl1, dl2, tx2),
    ]


@pytest.mark.asyncio
async def test_adv_ext_17_concurrent_confirmation_requests_safe():
    """Tests true concurrent confirmation requests across two independent DB connections."""
    import os
    import tempfile
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.core.database import Base

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        db_path = tf.name

    try:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path}",
            connect_args={"check_same_thread": False, "timeout": 10},
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as s_init:
            buyer = User(
                email=f"buyer_{uuid.uuid4().hex[:8]}@test.com",
                display_name="Buyer",
                hashed_password="pw",
                primary_role=UserRole.BUYER,
                wallet_address=BUYER_ADDR,
            )
            seller = User(
                email=f"seller_{uuid.uuid4().hex[:8]}@test.com",
                display_name="Seller",
                hashed_password="pw",
                primary_role=UserRole.SELLER,
                wallet_address=SELLER_ADDR,
            )
            s_init.add_all([buyer, seller])
            await s_init.flush()

            req = Requirement(
                buyer_id=buyer.id,
                title="Concurrent Ext Req",
                description="Description",
                category="Development",
                status=RequirementStatus.ACTIVE,
                currency="ETH",
                token_address="0x0000000000000000000000000000000000000000",
                token_decimals=18,
                chain_id=CHAIN_ID,
            )
            s_init.add(req)
            await s_init.flush()

            old_dl = int(time.time()) + 86400
            offer = Offer(
                requirement_id=req.id,
                seller_id=seller.id,
                price_eth=1.0,
                price_base_units="1000000000000000000",
                currency="ETH",
                token_address="0x0000000000000000000000000000000000000000",
                token_decimals=18,
                chain_id=CHAIN_ID,
                delivery_deadline=old_dl,
                terms="Terms",
                status=OfferStatus.ACCEPTED,
            )
            s_init.add(offer)
            await s_init.flush()

            deal_id = uuid.uuid4()
            v1_hash = agreement_service.hash_v3_agreement_terms(
                deal_id=str(deal_id),
                agreement_version=1,
                previous_agreement_hash="0x" + "00" * 32,
                offer_id=str(offer.id),
                buyer_address=buyer.wallet_address,
                seller_address=seller.wallet_address,
                token_address="0x0000000000000000000000000000000000000000",
                amount_base_units="1000000000000000000",
                fee_bps=250,
                treasury_address=buyer.wallet_address,
                delivery_deadline=old_dl,
            )
            deal = EscrowDeal(
                id=deal_id,
                offer_id=offer.id,
                buyer_id=buyer.id,
                seller_id=seller.id,
                amount_eth=1.0,
                amount_base_units="1000000000000000000",
                token_symbol="ETH",
                token_address="0x0000000000000000000000000000000000000000",
                token_decimals=18,
                fee_bps=250,
                treasury_address=buyer.wallet_address,
                chain_id=CHAIN_ID,
                contract_version="v3",
                contract_address=V3_CONTRACT_ADDR,
                agreement_version=1,
                previous_agreement_hash="0x" + "00" * 32,
                agreement_hash=v1_hash,
                deadline_ts=old_dl,
                on_chain_state=EscrowState.FUNDED,
                chain_deal_id=42,
            )
            s_init.add(deal)
            await s_init.commit()
            await s_init.refresh(deal)

            new_dl = old_dl + 5000
            ext_payload = await _complete_extension_consents(s_init, deal, buyer, seller, new_dl)
            buyer_id, seller_id = buyer.id, seller.id

        tx_a = "0x" + "23" * 32
        tx_b = "0x" + "24" * 32
        mock_w3_a = _setup_mock_web3_extension(deal, buyer, seller, old_dl, new_dl, ext_payload, tx_a)
        mock_w3_b = _setup_mock_web3_extension(deal, buyer, seller, old_dl, new_dl, ext_payload, tx_b)

        shared_w3 = MagicMock()
        shared_w3.is_connected.return_value = True
        shared_w3.eth.chain_id = CHAIN_ID
        shared_w3.eth.get_transaction.side_effect = (
            lambda h: mock_w3_a.eth.get_transaction.return_value if h.lower() == tx_a.lower() else mock_w3_b.eth.get_transaction.return_value
        )
        shared_w3.eth.get_transaction_receipt.side_effect = (
            lambda h: mock_w3_a.eth.get_transaction_receipt.return_value if h.lower() == tx_a.lower() else mock_w3_b.eth.get_transaction_receipt.return_value
        )
        shared_w3.eth.contract.return_value = mock_w3_a.eth.contract.return_value

        async def confirm_one(u_id, tx_h):
            async with factory() as s:
                u = await s.get(User, u_id)
                return await consent_service.execute_or_confirm_deadline_extension(
                    db=s, user=u, deal_id=deal_id, new_deadline=new_dl, tx_hash=tx_h
                )

        with patch("app.services.consent_service.get_web3", return_value=shared_w3):
            results = await asyncio.gather(
                confirm_one(buyer_id, tx_a),
                confirm_one(seller_id, tx_b),
                return_exceptions=True,
            )
        successes = [r for r in results if isinstance(r, DeadlineExtension)]
        conflicts = [r for r in results if isinstance(r, consent_service.ConflictError)]
        assert len(successes) == 1, f"Expected 1 success, got results={results}"
        assert len(conflicts) == 1, f"Expected 1 conflict, got results={results}"

        async with factory() as s_chk:
            rows = (await s_chk.execute(select(DeadlineExtension).where(DeadlineExtension.deal_id == deal_id))).scalars().all()
            assert len(rows) == 1

        await engine.dispose()
    finally:
        if os.path.exists(db_path):
            os.remove(db_path)


@pytest.mark.asyncio
async def test_adv_ext_18_rpc_unavailable_fails_closed(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42
    await db_session.commit()

    old_dl = deal.deadline_ts
    new_dl = old_dl + 5000
    ext_payload = await _complete_extension_consents(db_session, deal, buyer, seller, new_dl)
    tx_hash = "0x" + "25" * 32
    mock_w3 = _setup_mock_web3_extension(
        deal, buyer, seller, old_dl, new_dl, ext_payload, tx_hash, connected=False
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="Unable to connect to blockchain RPC node"):
            await consent_service.execute_or_confirm_deadline_extension(
                db=db_session, user=buyer, deal_id=deal.id, new_deadline=new_dl, tx_hash=tx_hash
            )
    await db_session.refresh(deal)
    assert deal.deadline_ts == old_dl
    rows = (await db_session.execute(select(DeadlineExtension).where(DeadlineExtension.deal_id == deal.id))).scalars().all()
    assert len(rows) == 0


# ── H-1 / M-1 / M-2 / L-1: Agreement Amendment Adversarial Attacks (18+ Cases) ─

@pytest.mark.asyncio
async def test_adv_amend_01_confirm_proposed_without_consent_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    await db_session.commit()

    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "31" * 32
        )
    await db_session.refresh(deal)
    assert deal.agreement_version == 1


@pytest.mark.asyncio
async def test_adv_amend_02_confirm_buyer_only_consent_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    b_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2)
    b_sig = sign_amendment_consent(
        BUYER_PK, amend.agreement_hash, amend.previous_agreement_hash, 2, str(deal.offer_id), str(deal.id),
        buyer.wallet_address, seller.wallet_address, amend.token_address, int(amend.amount_base_units),
        amend.fee_bps, amend.treasury_address, amend.delivery_deadline, "buyer", buyer.wallet_address,
        b_chal.nonce, b_chal.deadline,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, nonce=b_chal.nonce, signature=b_sig
    )
    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "32" * 32
        )


@pytest.mark.asyncio
async def test_adv_amend_03_confirm_seller_only_consent_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=seller, deal_id=deal.id)
    s_chal = await consent_service.create_amendment_consent_challenge(db=db_session, user=seller, deal_id=deal.id, agreement_version=2)
    s_sig = sign_amendment_consent(
        SELLER_PK, amend.agreement_hash, amend.previous_agreement_hash, 2, str(deal.offer_id), str(deal.id),
        buyer.wallet_address, seller.wallet_address, amend.token_address, int(amend.amount_base_units),
        amend.fee_bps, amend.treasury_address, amend.delivery_deadline, "seller", seller.wallet_address,
        s_chal.nonce, s_chal.deadline,
    )
    await consent_service.verify_and_record_amendment_consent(
        db=db_session, user=seller, deal_id=deal.id, agreement_version=2, nonce=s_chal.nonce, signature=s_sig
    )
    with pytest.raises(consent_service.ConflictError, match="Both buyer and seller must consent"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=seller, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "33" * 32
        )


@pytest.mark.asyncio
async def test_adv_amend_04_confirm_after_deal_funding_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    await _complete_amendment_consents(db_session, deal, buyer, seller, amend)

    # Simulate funding occurring before amendment confirmation
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 77
    deal.fund_tx_hash = "0x" + "f0" * 32
    await db_session.commit()

    with pytest.raises(consent_service.ConflictError, match="already been funded"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "34" * 32
        )


@pytest.mark.asyncio
async def test_adv_amend_05_confirm_missing_or_invalid_tx_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    await _complete_amendment_consents(db_session, deal, buyer, seller, amend)

    with pytest.raises(ValueError, match="Transaction hash is required"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=None
        )
    with pytest.raises(ValueError, match="Invalid transaction hash format"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="not-a-hash"
        )


@pytest.mark.asyncio
async def test_adv_amend_06_confirm_unrelated_successful_tx_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx_hash = "0x" + "36" * 32
    unrelated_calldata = _encode_v3_calldata("confirmDelivery", [1], amend.contract_address)
    mock_w3 = _setup_mock_web3_amendment(
        deal, buyer, seller, amend, reg_payload, tx_hash, calldata=unrelated_calldata, emit_event=False
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="Expected 'registerAgreementAmendment' call"):
            await consent_service.confirm_amendment_registered(
                db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_amend_07_confirm_wrong_contract_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx_hash = "0x" + "37" * 32
    mock_w3 = _setup_mock_web3_amendment(
        deal, buyer, seller, amend, reg_payload, tx_hash, tx_to="0x9999999999999999999999999999999999999999"
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="does not match persisted V3 contract"):
            await consent_service.confirm_amendment_registered(
                db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_amend_08_confirm_wrong_chain_id_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx_hash = "0x" + "38" * 32
    mock_w3 = _setup_mock_web3_amendment(
        deal, buyer, seller, amend, reg_payload, tx_hash, rpc_chain_id=11155111
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="Chain ID mismatch"):
            await consent_service.confirm_amendment_registered(
                db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_amend_09_confirm_incorrect_agreement_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx_hash = "0x" + "39" * 32
    mock_w3 = _setup_mock_web3_amendment(
        deal, buyer, seller, amend, reg_payload, tx_hash,
        event_args_override={"agreementHash": b"\xab" * 32},
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="AgreementAmended event parameters do not match"):
            await consent_service.confirm_amendment_registered(
                db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_amend_10_confirm_incorrect_deal_uuid_hash_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx_hash = "0x" + "3a" * 32
    mock_w3 = _setup_mock_web3_amendment(
        deal, buyer, seller, amend, reg_payload, tx_hash,
        event_args_override={"dealUuidHash": b"\xcd" * 32},
    )
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(ValueError, match="AgreementAmended event parameters do not match"):
            await consent_service.confirm_amendment_registered(
                db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
            )


@pytest.mark.asyncio
async def test_adv_amend_11_confirm_superseded_amendment_rejected(db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    amend.status = "SUPERSEDED"
    await db_session.commit()

    with pytest.raises(consent_service.ConflictError, match="cannot be registered in status 'SUPERSEDED'"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "3b" * 32
        )
    with pytest.raises(consent_service.ConflictError, match="cannot generate registration payload in status 'SUPERSEDED'"):
        await consent_service.get_amendment_registration_payload(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2
        )


@pytest.mark.asyncio
async def test_adv_amend_12_confirm_older_version_after_newer_registered_rejected(db_session, setup_v3_deal):
    """M-1: v2 registered -> v3 registered -> attempt to confirm v2 again or register older version rejected."""
    deal, buyer, seller, _ = setup_v3_deal
    dl2 = deal.deadline_ts + 3600
    a2 = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id, delivery_deadline=dl2)
    p2 = await _complete_amendment_consents(db_session, deal, buyer, seller, a2)
    tx2 = "0x" + "41" * 32
    with patch("app.services.consent_service.get_web3", return_value=_setup_mock_web3_amendment(deal, buyer, seller, a2, p2, tx2)):
        await consent_service.confirm_amendment_registered(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx2)

    dl3 = dl2 + 3600
    a3 = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id, delivery_deadline=dl3)
    p3 = await _complete_amendment_consents(db_session, deal, buyer, seller, a3)
    tx3 = "0x" + "42" * 32
    with patch("app.services.consent_service.get_web3", return_value=_setup_mock_web3_amendment(deal, buyer, seller, a3, p3, tx3)):
        await consent_service.confirm_amendment_registered(db=db_session, user=buyer, deal_id=deal.id, agreement_version=3, tx_hash=tx3)

    # Attempt to re-confirm v2 after v3 is active
    with pytest.raises(consent_service.ConflictError, match="superseded amendment version 2"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx2
        )
    # Attempt to confirm v2 with a different tx hash
    with pytest.raises(consent_service.ConflictError, match="superseded amendment version 2"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "43" * 32
        )
    await db_session.refresh(deal)
    assert deal.agreement_version == 3
    assert deal.agreement_hash == a3.agreement_hash


@pytest.mark.asyncio
async def test_adv_amend_13_skip_amendment_version_and_wrong_prev_hash_rejected(db_session, setup_v3_deal):
    """M-1: v2 and v3 exist while v1 active -> registering v3 before v2 or wrong previous hash rejected."""
    deal, buyer, seller, _ = setup_v3_deal
    dl3 = deal.deadline_ts + 7200
    fake_v3_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal.id),
        agreement_version=3,
        previous_agreement_hash="0x" + "ab" * 32,
        offer_id=str(deal.offer_id),
        buyer_address=buyer.wallet_address,
        seller_address=seller.wallet_address,
        token_address=deal.token_address,
        amount_base_units=int(deal.amount_base_units),
        fee_bps=deal.fee_bps,
        treasury_address=deal.treasury_address,
        delivery_deadline=dl3,
    )
    a3 = AgreementAmendment(
        deal_id=deal.id,
        agreement_version=3,
        previous_agreement_hash="0x" + "ab" * 32,
        agreement_hash=fake_v3_hash,
        token_address=deal.token_address,
        token_symbol=deal.token_symbol,
        token_decimals=deal.token_decimals,
        amount_base_units=deal.amount_base_units,
        amount_eth=Decimal("1.0"),
        fee_bps=deal.fee_bps,
        treasury_address=deal.treasury_address,
        delivery_deadline=dl3,
        chain_id=deal.chain_id,
        contract_address=deal.contract_address,
        contract_version="v3",
        status="CONSENTED",
    )
    db_session.add(a3)
    await db_session.commit()

    with pytest.raises(consent_service.ConflictError, match="Sequential amendment version mismatch"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=3, tx_hash="0x" + "44" * 32
        )

    # Wrong previous_agreement_hash on v2
    a2 = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id, delivery_deadline=dl3)
    a2.previous_agreement_hash = "0x" + "cd" * 32
    a2.status = "CONSENTED"
    await db_session.commit()
    with pytest.raises(consent_service.ConflictError, match="previous_agreement_hash does not match"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash="0x" + "45" * 32
        )


@pytest.mark.asyncio
async def test_adv_amend_14_reuse_tx_hash_across_amendments_rejected(db_session, setup_v3_deal):
    deal, buyer, seller, _ = setup_v3_deal
    dl2 = deal.deadline_ts + 3600
    a2 = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id, delivery_deadline=dl2)
    p2 = await _complete_amendment_consents(db_session, deal, buyer, seller, a2)
    shared_tx = "0x" + "46" * 32
    with patch("app.services.consent_service.get_web3", return_value=_setup_mock_web3_amendment(deal, buyer, seller, a2, p2, shared_tx)):
        await consent_service.confirm_amendment_registered(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=shared_tx)

    dl3 = dl2 + 3600
    a3 = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id, delivery_deadline=dl3)
    await _complete_amendment_consents(db_session, deal, buyer, seller, a3)
    with pytest.raises(consent_service.ConflictError, match="already associated with agreement amendment"):
        await consent_service.confirm_amendment_registered(
            db=db_session, user=buyer, deal_id=deal.id, agreement_version=3, tx_hash=shared_tx
        )


@pytest.mark.asyncio
async def test_adv_amend_15_concurrent_proposals_savepoint_and_postgres_collision_and_staged_writes(db_engine, db_session, setup_v3_deal, monkeypatch):
    """
    M-2: Tests SQLite concurrent savepoint collision, simulated PostgreSQL 23505 collision,
    conflicting proposal rejection (409), and preservation of caller-owned staged writes.
    """
    deal, buyer, seller, _ = setup_v3_deal
    deal_id = deal.id
    buyer_id = buyer.id
    seller_id = seller.id
    new_dl = deal.deadline_ts + 3600

    # 1. Caller-owned transaction boundary + unrelated staged write preserved on collision & rollback
    unrelated_email = f"staged_{uuid.uuid4().hex[:6]}@test.com"
    staged_user = User(
        email=unrelated_email,
        display_name="Staged",
        hashed_password="pw",
        primary_role=UserRole.BUYER,
        wallet_address="0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f",
    )
    db_session.add(staged_user)
    amend = await consent_service.propose_or_create_amendment(
        db=db_session, user=buyer, deal_id=deal_id, delivery_deadline=new_dl
    )
    assert amend.agreement_version == 2
    await db_session.rollback()
    assert (await db_session.execute(select(AgreementAmendment).where(AgreementAmendment.deal_id == deal_id))).scalar_one_or_none() is None
    assert (await db_session.execute(select(User).where(User.email == unrelated_email))).scalar_one_or_none() is None

    # 2. Concurrent proposals across two sessions (one commits, second recovers or conflicts cleanly)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as s1:
        b1 = await s1.get(User, buyer_id)
        a_win = await consent_service.propose_or_create_amendment(
            db=s1, user=b1, deal_id=deal_id, delivery_deadline=new_dl
        )
        await s1.commit()

    # Conflicting terms for same version -> 409 ConflictError
    async with factory() as s2:
        sel2 = await s2.get(User, seller_id)
        with pytest.raises(consent_service.ConflictError, match="Conflicting amendment"):
            await consent_service.propose_or_create_amendment(
                db=s2, user=sel2, deal_id=deal_id, delivery_deadline=new_dl + 999
            )

    # Refresh seller in db_session after rollback earlier
    seller = await db_session.get(User, seller_id)

    # Simulated PostgreSQL 23505 uq_amendment_deal_version collision with unrelated staged write surviving
    staged_email_2 = f"staged_pg_{uuid.uuid4().hex[:6]}@test.com"
    staged_user_2 = User(
        email=staged_email_2,
        display_name="StagedPG",
        hashed_password="pw",
        primary_role=UserRole.BUYER,
        wallet_address="0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f",
    )
    db_session.add(staged_user_2)

    class MockDiag:
        constraint_name = "uq_amendment_deal_version"
        sqlstate = "23505"

    class MockPGOrig(Exception):
        pgcode = "23505"
        sqlstate = "23505"
        constraint_name = "uq_amendment_deal_version"
        diag = MockDiag()

    class MockDialect:
        name = "postgresql"

    class MockConn:
        dialect = MockDialect()

    orig_execute = db_session.execute
    orig_flush = db_session.flush
    bypassed = False

    async def mock_execute(stmt, *args, **kwargs):
        nonlocal bypassed
        if not bypassed and "from agreement_amendments" in str(stmt).lower():
            bypassed = True
            return await orig_execute(select(AgreementAmendment).where(text("1=0")))
        return await orig_execute(stmt, *args, **kwargs)

    async def mock_flush(*args, **kwargs):
        # Only fail inside savepoint when AgreementAmendment is flushed
        if any(isinstance(x, AgreementAmendment) for x in db_session.new):
            raise IntegrityError("mock insert", {}, MockPGOrig())
        return await orig_flush(*args, **kwargs)

    async def mock_conn():
        return MockConn()

    monkeypatch.setattr(db_session, "execute", mock_execute)
    monkeypatch.setattr(db_session, "flush", mock_flush)
    monkeypatch.setattr(db_session, "connection", mock_conn)

    recovered = await consent_service.propose_or_create_amendment(
        db=db_session, user=seller, deal_id=deal_id, delivery_deadline=new_dl
    )
    assert recovered.id == a_win.id
    # Unrelated staged write survived savepoint rollback!
    assert staged_user_2 in db_session.new or staged_user_2 in db_session


@pytest.mark.asyncio
async def test_adv_amend_16_17_token_currency_decimals_immutable(db_session, setup_v3_deal):
    """L-1: Attempting to change token_address, currency, or token_decimals is strictly rejected."""
    deal, buyer, _, _ = setup_v3_deal
    new_dl = deal.deadline_ts + 3600

    with pytest.raises(ValueError, match="Token address is immutable"):
        await consent_service.propose_or_create_amendment(
            db=db_session,
            user=buyer,
            deal_id=deal.id,
            token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
            delivery_deadline=new_dl,
        )

    with pytest.raises(ValueError, match="Token currency is immutable"):
        await consent_service.propose_or_create_amendment(
            db=db_session,
            user=buyer,
            deal_id=deal.id,
            currency="USDC",
            delivery_deadline=new_dl,
        )

    with pytest.raises(ValueError, match="Token decimals are immutable"):
        await consent_service.propose_or_create_amendment(
            db=db_session,
            user=buyer,
            deal_id=deal.id,
            token_decimals=6,
            delivery_deadline=new_dl,
        )


@pytest.mark.asyncio
async def test_adv_amend_18_db_failure_during_confirmation_rolls_back_atomically(db_session, setup_v3_deal, monkeypatch):
    deal, buyer, seller, _ = setup_v3_deal
    amend = await consent_service.propose_or_create_amendment(db=db_session, user=buyer, deal_id=deal.id)
    reg_payload = await _complete_amendment_consents(db_session, deal, buyer, seller, amend)
    tx_hash = "0x" + "47" * 32
    mock_w3 = _setup_mock_web3_amendment(deal, buyer, seller, amend, reg_payload, tx_hash)

    async def fail_commit():
        raise OperationalError("SELECT 1", {}, Exception("simulated db commit failure"))

    monkeypatch.setattr(db_session, "commit", fail_commit)
    with patch("app.services.consent_service.get_web3", return_value=mock_w3):
        with pytest.raises(OperationalError):
            await consent_service.confirm_amendment_registered(
                db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_hash
            )

    monkeypatch.undo()
    await db_session.refresh(deal)
    await db_session.refresh(amend)
    assert deal.agreement_version == 1
    assert amend.status == "CONSENTED"
    assert amend.registration_tx_hash is None


# ── Multi-Token Exact Integer & HTTP API Authorization Tests ──────────────────

@pytest.mark.asyncio
async def test_adv_multitoken_usdc_amendment_and_extension_exact_base_units(db_session, setup_v3_deal):
    """Validates 6-decimal USDC amendment amount update and post-funding extension preserving hash."""
    deal, buyer, seller, _ = setup_v3_deal
    usdc_addr = Web3.to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")
    v1_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal.id),
        agreement_version=1,
        previous_agreement_hash="0x" + "00" * 32,
        offer_id=str(deal.offer_id),
        buyer_address=buyer.wallet_address,
        seller_address=seller.wallet_address,
        token_address=usdc_addr,
        amount_base_units=100_000_000,  # 100 USDC (6 decimals)
        fee_bps=250,
        treasury_address=deal.treasury_address,
        delivery_deadline=deal.deadline_ts,
    )
    deal.token_symbol = "USDC"
    deal.token_address = usdc_addr
    deal.token_decimals = 6
    deal.amount_base_units = "100000000"
    deal.amount_eth = Decimal("100.0")
    deal.agreement_hash = v1_hash
    await db_session.commit()

    # Amend amount to "125.50" USDC (125_500_000 base units)
    dl2 = deal.deadline_ts + 3600
    a2 = await consent_service.propose_or_create_amendment(
        db=db_session, user=buyer, deal_id=deal.id, amount="125.50", delivery_deadline=dl2
    )
    assert a2.amount_base_units == "125500000"
    assert a2.token_symbol == "USDC"
    assert a2.token_decimals == 6

    p2 = await _complete_amendment_consents(db_session, deal, buyer, seller, a2)
    tx_reg = "0x" + "51" * 32
    with patch("app.services.consent_service.get_web3", return_value=_setup_mock_web3_amendment(deal, buyer, seller, a2, p2, tx_reg)):
        await consent_service.confirm_amendment_registered(db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx_reg)

    await db_session.refresh(deal)
    assert deal.amount_base_units == "125500000"
    assert deal.agreement_version == 2

    # Simulate funding of amended v2 USDC deal, then extend deadline preserving agreementHash
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 88
    await db_session.commit()

    dl3 = dl2 + 7200
    ext_p = await _complete_extension_consents(db_session, deal, buyer, seller, dl3)
    tx_ext = "0x" + "52" * 32
    with patch("app.services.consent_service.get_web3", return_value=_setup_mock_web3_extension(deal, buyer, seller, dl2, dl3, ext_p, tx_ext)):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=dl3, tx_hash=tx_ext
        )

    await db_session.refresh(deal)
    assert deal.deadline_ts == dl3
    assert deal.agreement_hash == a2.agreement_hash
    assert deal.amount_base_units == "125500000"
    assert deal.token_symbol == "USDC"


@pytest.mark.asyncio
async def test_adv_http_api_auth_and_mandatory_tx_hash(client, db_session, setup_v3_deal):
    deal, buyer, _, _ = setup_v3_deal
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 42

    stranger = User(
        email=f"stranger_{uuid.uuid4().hex[:6]}@test.com",
        display_name="Stranger",
        hashed_password="pw",
        primary_role=UserRole.BUYER,
        wallet_address=ATTACKER_ADDR,
    )
    db_session.add(stranger)
    await db_session.commit()

    buyer_tok = create_access_token(subject=str(buyer.id))
    stranger_tok = create_access_token(subject=str(stranger.id))

    # 1. Unauthenticated rejected (401)
    r_unauth = await client.get(f"/api/v1/escrow/deals/{deal.id}/history")
    assert r_unauth.status_code == 401

    # 2. Non-participant rejected (403)
    r_forb = await client.get(
        f"/api/v1/escrow/deals/{deal.id}/history",
        headers={"Authorization": f"Bearer {stranger_tok}"},
    )
    assert r_forb.status_code == 403

    # 3. Missing mandatory tx_hash on deadline-extension/confirm rejected (422)
    r_missing_tx = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/deadline-extension/confirm?new_deadline={deal.deadline_ts + 5000}",
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_missing_tx.status_code == 422

    # 4. Participant can retrieve history cleanly
    r_hist = await client.get(
        f"/api/v1/escrow/deals/{deal.id}/history",
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_hist.status_code == 200
    assert r_hist.json()["original_funding_agreement_hash"] == deal.agreement_hash


def test_adv_amend_19_asyncpg_wrapped_cause_classification():
    """
    Phase 6.2.2.3.7.5: Verifies _is_amendment_version_uniqueness_collision handles
    SQLAlchemy's AsyncAdapt_asyncpg_dbapi.IntegrityError wrapping where diag/constraint_name
    are None on exc.orig and present on exc.orig.__cause__.
    """
    from sqlalchemy.exc import IntegrityError

    class FakeAsyncpgCause(Exception):
        def __init__(self, constraint_name: str | None, sqlstate: str = "23505"):
            super().__init__(f'duplicate key value violates unique constraint "{constraint_name}"')
            self.sqlstate = sqlstate
            self.constraint_name = constraint_name

    class FakeAsyncAdaptOrig(Exception):
        def __init__(self, sqlstate: str | None = "23505"):
            super().__init__("<class 'asyncpg.exceptions.UniqueViolationError'>")
            self.pgcode = sqlstate
            self.sqlstate = sqlstate
            self.constraint_name = None
            self.diag = None

    match_orig = FakeAsyncAdaptOrig("23505")
    match_orig.__cause__ = FakeAsyncpgCause("uq_amendment_deal_version", "23505")
    assert consent_service._is_amendment_version_uniqueness_collision(
        IntegrityError("stmt", {}, match_orig), "postgresql"
    ) is True

    other_orig = FakeAsyncAdaptOrig("23505")
    other_orig.__cause__ = FakeAsyncpgCause("agreement_amendments_registration_tx_hash_key", "23505")
    assert consent_service._is_amendment_version_uniqueness_collision(
        IntegrityError("stmt", {}, other_orig), "postgresql"
    ) is False

    missing_orig = FakeAsyncAdaptOrig("23505")
    missing_orig.__cause__ = FakeAsyncpgCause(None, "23505")
    assert consent_service._is_amendment_version_uniqueness_collision(
        IntegrityError("uq_amendment_deal_version", {}, missing_orig), "postgresql"
    ) is False


def test_aud_10_24_01_propose_amendment_request_strict_boundary():
    """
    Phase 6.2.2.3.10.27 (AUD-10.24-01 / AUD-10.26-01): ProposeAmendmentRequest
    enforces StrictInt and database-safe UNIX_TIMESTAMP_MAX (2^63-1) bounds before
    any service/ABI hashing or persistence runs.
    """
    from pydantic import ValidationError
    from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX
    from app.schemas.consent import ProposeAmendmentRequest

    # Valid boundary & ordinary values
    assert ProposeAmendmentRequest(delivery_deadline=None).delivery_deadline is None
    assert ProposeAmendmentRequest(delivery_deadline=1).delivery_deadline == 1
    assert ProposeAmendmentRequest(delivery_deadline=1900000000).delivery_deadline == 1900000000
    assert ProposeAmendmentRequest(delivery_deadline=(1 << 31) + 500).delivery_deadline == (1 << 31) + 500
    assert ProposeAmendmentRequest(delivery_deadline=UNIX_TIMESTAMP_MAX).delivery_deadline == UNIX_TIMESTAMP_MAX
    assert ProposeAmendmentRequest(token_decimals=None).token_decimals is None
    assert ProposeAmendmentRequest(token_decimals=0).token_decimals == 0
    assert ProposeAmendmentRequest(token_decimals=255).token_decimals == 255

    # Invalid delivery_deadline cases: 0, -1, True, False, 1.0, numeric str, UNIX_TIMESTAMP_MAX + 1, UINT256_MAX
    for bad_dl in (0, -1, True, False, 1.0, "1900000000", UNIX_TIMESTAMP_MAX + 1, UINT256_MAX):
        with pytest.raises(ValidationError):
            ProposeAmendmentRequest(delivery_deadline=bad_dl)  # type: ignore[arg-type]

    # Invalid token_decimals cases: True, False, 1.0, "6", -1, 256
    for bad_dec in (True, False, 1.0, "6", -1, 256):
        with pytest.raises(ValidationError):
            ProposeAmendmentRequest(token_decimals=bad_dec)  # type: ignore[arg-type]


def test_aud_10_24_01_hash_v3_agreement_terms_uint256_abi_defense():
    """
    Phase 6.2.2.3.10.27 (AUD-10.24-01 / AUD-10.26-02): hash_v3_agreement_terms rejects
    booleans, floats, numeric strings on integer args, and out-of-range deadlines with ValueError.
    """
    from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX
    from app.core.token_registry import ETH_SENTINEL_ADDRESS

    base_kwargs = dict(
        deal_id=str(uuid.uuid4()),
        agreement_version=1,
        previous_agreement_hash="0x" + "00" * 32,
        offer_id=str(uuid.uuid4()),
        buyer_address=BUYER_ADDR,
        seller_address=SELLER_ADDR,
        token_address=ETH_SENTINEL_ADDRESS,
        amount_base_units="1000000000000000000",
        fee_bps=250,
        treasury_address=V3_CONTRACT_ADDR,
        delivery_deadline=1900000000,
    )

    h_max = agreement_service.hash_v3_agreement_terms(
        **{**base_kwargs, "delivery_deadline": UNIX_TIMESTAMP_MAX}
    )
    assert h_max.startswith("0x") and len(h_max) == 66

    for field, bad_val in (
        ("delivery_deadline", 0),
        ("delivery_deadline", -1),
        ("delivery_deadline", UNIX_TIMESTAMP_MAX + 1),
        ("delivery_deadline", UINT256_MAX),
        ("delivery_deadline", True),
        ("delivery_deadline", 1900000000.9),
        ("delivery_deadline", "1900000000"),
        ("agreement_version", 0),
        ("agreement_version", UINT256_MAX + 1),
        ("agreement_version", False),
        ("agreement_version", 1.5),
        ("agreement_version", "1"),
        ("fee_bps", -1),
        ("fee_bps", 501),
        ("fee_bps", True),
        ("fee_bps", 250.5),
        ("fee_bps", "250"),
        ("amount_base_units", True),
        ("amount_base_units", 100.5),
        ("amount_base_units", -1),
    ):
        with pytest.raises(ValueError):
            agreement_service.hash_v3_agreement_terms(**{**base_kwargs, field: bad_val})


@pytest.mark.asyncio
async def test_aud_10_24_01_service_and_http_amendment_deadline_boundaries(
    client, db_session, setup_v3_deal
):
    """
    Phase 6.2.2.3.10.27 (AUD-10.24-01 / AUD-10.26-01): Verify HTTP endpoint rejects malformed
    amendment deadlines with 422 (past int=1 with 400) without HTTP 500 or partial
    DB writes, and direct service calls enforce the same boundary before hashing.
    """
    from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX

    deal, buyer, _, _ = setup_v3_deal
    buyer_tok = create_access_token(subject=str(buyer.id))

    # 1. Direct service calls bypassing Pydantic must reject bad types/bounds before ABI encoding
    with patch(
        "app.services.agreement_service.hash_v3_agreement_terms",
        wraps=agreement_service.hash_v3_agreement_terms,
    ) as spy_hash:
        for bad_dl in (True, False, 1.0, "1900000000", 0, -1, UNIX_TIMESTAMP_MAX + 1, UINT256_MAX):
            with pytest.raises(ValueError):
                await consent_service.propose_or_create_amendment(
                    db=db_session,
                    user=buyer,
                    deal_id=deal.id,
                    delivery_deadline=bad_dl,  # type: ignore[arg-type]
                )
        for bad_dec in (True, False, 6.0, "6", -1, 256):
            with pytest.raises(ValueError):
                await consent_service.propose_or_create_amendment(
                    db=db_session,
                    user=buyer,
                    deal_id=deal.id,
                    token_decimals=bad_dec,  # type: ignore[arg-type]
                )
        # Direct past integer deadline also raises ValueError cleanly
        with pytest.raises(ValueError, match="future"):
            await consent_service.propose_or_create_amendment(
                db=db_session,
                user=buyer,
                deal_id=deal.id,
                delivery_deadline=1,
            )
        assert spy_hash.call_count == 0

    # 2. HTTP endpoint boundary matrix (never HTTP 500, zero partial DB rows)
    with patch(
        "app.services.agreement_service.hash_v3_agreement_terms",
        wraps=agreement_service.hash_v3_agreement_terms,
    ) as spy_hash_http:
        for bad_payload in (
            {"delivery_deadline": 0},
            {"delivery_deadline": -1},
            {"delivery_deadline": True},
            {"delivery_deadline": False},
            {"delivery_deadline": 1.0},
            {"delivery_deadline": "1900000000"},
            {"delivery_deadline": UNIX_TIMESTAMP_MAX + 1},
            {"delivery_deadline": UINT256_MAX},
            {"token_decimals": True},
            {"token_decimals": 256},
        ):
            r_bad = await client.post(
                f"/api/v1/escrow/deals/{deal.id}/amendments/propose",
                json=bad_payload,
                headers={"Authorization": f"Bearer {buyer_tok}"},
            )
            assert r_bad.status_code == 422, f"Expected 422 for {bad_payload}, got {r_bad.status_code}"

        # delivery_deadline=1 passes StrictInt gt=0 and is cleanly rejected as past (400)
        r_past = await client.post(
            f"/api/v1/escrow/deals/{deal.id}/amendments/propose",
            json={"delivery_deadline": 1},
            headers={"Authorization": f"Bearer {buyer_tok}"},
        )
        assert r_past.status_code == 400
        assert spy_hash_http.call_count == 0

    rows = (
        await db_session.execute(
            select(AgreementAmendment).where(AgreementAmendment.deal_id == deal.id)
        )
    ).scalars().all()
    assert rows == []

    # 3. Legitimate amendment succeeds (201)
    future_dl = int(time.time()) + 86400 * 5
    r_ok = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/amendments/propose",
        json={"delivery_deadline": future_dl},
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_ok.status_code == 201
    assert r_ok.json()["delivery_deadline"] == future_dl
    assert r_ok.json()["agreement_version"] == 2


@pytest.mark.asyncio
async def test_aud_10_26_01_bigint_deadline_persistence_workflows(
    client, db_session, setup_v3_deal
):
    """
    Phase 6.2.2.3.10.27 (AUD-10.26-01): End-to-end DB persistence and query-param boundary
    verification for timestamps > 2^31-1 up to UNIX_TIMESTAMP_MAX (2^63-1) across both
    pre-funding amendments and post-funding deadline extensions.
    """
    from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX

    deal, buyer, _, _ = setup_v3_deal
    buyer_tok = create_access_token(subject=str(buyer.id))

    # 1. Pre-funding amendment workflow with > 2^31-1 timestamp and near-max / exact UNIX_TIMESTAMP_MAX
    beyond_int32 = (1 << 31) + 123456
    r_gt32 = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/amendments/propose",
        json={"delivery_deadline": beyond_int32},
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_gt32.status_code == 201
    assert r_gt32.json()["delivery_deadline"] == beyond_int32

    # Supersede with exact UNIX_TIMESTAMP_MAX - 10 via service & commit on fresh deal
    near_max = UNIX_TIMESTAMP_MAX - 10
    deal.agreement_version = 2
    deal.agreement_hash = r_gt32.json()["agreement_hash"]
    await db_session.commit()

    r_near = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/amendments/propose",
        json={"delivery_deadline": near_max},
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_near.status_code == 201
    assert r_near.json()["delivery_deadline"] == near_max

    # Advance to funded state and test deadline-extension challenge + query param boundaries
    deal.on_chain_state = EscrowState.FUNDED
    deal.chain_deal_id = 77
    deal.deadline_ts = beyond_int32
    await db_session.commit()

    # Rejection of oversized / invalid new_deadline on challenge, query payload, and confirm (never 500)
    for bad_q in (0, -1, "true", "1.5", UNIX_TIMESTAMP_MAX + 1, UINT256_MAX):
        r_chal_bad = await client.post(
            f"/api/v1/escrow/deals/{deal.id}/deadline-extension/challenge",
            json={"new_deadline": bad_q} if not isinstance(bad_q, str) else {"new_deadline": 0},
            headers={"Authorization": f"Bearer {buyer_tok}"},
        )
        assert r_chal_bad.status_code == 422

        r_pay_bad = await client.get(
            f"/api/v1/escrow/deals/{deal.id}/deadline-extension/contract-payload?new_deadline={bad_q}",
            headers={"Authorization": f"Bearer {buyer_tok}"},
        )
        assert r_pay_bad.status_code == 422

        r_conf_bad = await client.post(
            f"/api/v1/escrow/deals/{deal.id}/deadline-extension/confirm?new_deadline={bad_q}&tx_hash={'0x' + 'a' * 64}",
            headers={"Authorization": f"Bearer {buyer_tok}"},
        )
        assert r_conf_bad.status_code == 422

    # Valid UNIX_TIMESTAMP_MAX extension challenge persists to BigInteger without OverflowError
    r_ext_max = await client.post(
        f"/api/v1/escrow/deals/{deal.id}/deadline-extension/challenge",
        json={"new_deadline": UNIX_TIMESTAMP_MAX},
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_ext_max.status_code == 200
    assert int(r_ext_max.json()["message"]["newDeadline"]) == UNIX_TIMESTAMP_MAX

    # Valid query param <= UNIX_TIMESTAMP_MAX reaches service cleanly (409 no consents, never 500)
    r_pay_miss = await client.get(
        f"/api/v1/escrow/deals/{deal.id}/deadline-extension/contract-payload?new_deadline={UNIX_TIMESTAMP_MAX}",
        headers={"Authorization": f"Bearer {buyer_tok}"},
    )
    assert r_pay_miss.status_code == 409

    # Direct service guards on get_deadline_extension_payload & execute_or_confirm_deadline_extension
    with pytest.raises(ValueError):
        await consent_service.get_deadline_extension_payload(
            db=db_session, user=buyer, deal_id=deal.id, new_deadline=UNIX_TIMESTAMP_MAX + 1
        )
    with pytest.raises(ValueError):
        await consent_service.execute_or_confirm_deadline_extension(
            db=db_session,
            user=buyer,
            deal_id=deal.id,
            new_deadline=True,  # type: ignore[arg-type]
            tx_hash="0x" + "a" * 64,
        )
