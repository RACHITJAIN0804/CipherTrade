"""
Cryptographic agreement consent service (EIP-712).

Phase 5D.3: Cryptographic Agreement Consent.

Enforces that both buyer and seller independently review and cryptographically
sign the exact same canonical agreement terms (agreement_hash) using EIP-712 typed-data
signatures before escrow funding can proceed.
"""
from __future__ import annotations

import logging
import secrets
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from eth_account import Account
from eth_account.messages import encode_typed_data
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from web3 import Web3

from app.config import get_settings
from app.core.blockchain import (
    ANVIL_DEFAULT_TREASURY_ADDRESS,
    SUPPORTED_CHAIN_IDS,
    get_escrow_v3_contract,
    get_web3,
    load_v3_contract_abi,
    resolve_rpc_url_for_chain,
    resolve_v1_contract_address,
    resolve_v2_contract_address,
    resolve_v3_platform_fee_bps,
    resolve_v3_treasury_address,
    scrub_rpc_secrets,
    verify_v3_onchain_treasury_and_fee_parity,
)
from app.core.numeric import (
    UINT256_MAX,
    UNIX_TIMESTAMP_MAX,
    validate_base_units_str,
    validate_unix_timestamp,
)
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
    User,
)
from app.schemas.consent import (
    AgreementAmendmentRead,
    AgreementLifecycleHistoryResponse,
    CommercialAgreementPayload,
    CommercialAgreementV3Payload,
    ConsentChallengeResponse,
    ConsentPartyDetail,
    ConsentStatusResponse,
    ConsentVerifyResponse,
    ContractDeadlineExtensionPayloadResponse,
    ContractFundingPayloadResponse,
    ContractRegistrationPayloadResponse,
    DeadlineExtensionChallengeResponse,
    DeadlineExtensionRead,
    PartyConsentProofPayload,
)
from app.services import agreement_service, escrow_service
from app.core.token_registry import (
    CHAIN_ID_SEPOLIA,
    ETH_SENTINEL_ADDRESS,
    UnsupportedChainError,
    get_token_registry,
)
from app.core.token_conversion import from_base_units, to_base_units, to_exact_uint256_str

logger = logging.getLogger(__name__)

CONSENT_DOMAIN_NAME = "CipherTrade"
CONSENT_DOMAIN_VERSION = "1"
CONSENT_DOMAIN_VERSION_V3 = "3"
CONSENT_PRIMARY_TYPE = "AgreementConsent"

# Phase 5E: Authoritative 11-Field EIP-712 Schema (V1/V2)
CONSENT_EIP712_TYPES = {
    "AgreementConsent": [
        {"name": "agreementHash", "type": "bytes32"},
        {"name": "offerId", "type": "string"},
        {"name": "dealId", "type": "string"},
        {"name": "buyer", "type": "address"},
        {"name": "seller", "type": "address"},
        {"name": "amount", "type": "uint256"},
        {"name": "deliveryDeadline", "type": "uint256"},
        {"name": "partyRole", "type": "string"},
        {"name": "signer", "type": "address"},
        {"name": "nonce", "type": "string"},
        {"name": "deadline", "type": "uint256"},
    ]
}

# Phase 6.1.6 / 6.2.2.3.4: Authoritative 16-Field EIP-712 Schema (V3)
CONSENT_EIP712_TYPES_V3 = {
    "AgreementConsent": [
        {"name": "agreementHash", "type": "bytes32"},
        {"name": "previousAgreementHash", "type": "bytes32"},
        {"name": "agreementVersion", "type": "uint256"},
        {"name": "offerId", "type": "string"},
        {"name": "dealId", "type": "string"},
        {"name": "buyer", "type": "address"},
        {"name": "seller", "type": "address"},
        {"name": "token", "type": "address"},
        {"name": "amount", "type": "uint256"},
        {"name": "feeBps", "type": "uint256"},
        {"name": "treasury", "type": "address"},
        {"name": "deliveryDeadline", "type": "uint256"},
        {"name": "partyRole", "type": "string"},
        {"name": "signer", "type": "address"},
        {"name": "nonce", "type": "string"},
        {"name": "deadline", "type": "uint256"},
    ]
}

# Phase 6.2.2.3.7: Authoritative 11-Field EIP-712 Schema for Post-Funding DeadlineExtension
DEADLINE_EXTENSION_EIP712_TYPES = {
    "DeadlineExtension": [
        {"name": "chainDealId", "type": "uint256"},
        {"name": "dealUuidHash", "type": "bytes32"},
        {"name": "agreementHash", "type": "bytes32"},
        {"name": "buyer", "type": "address"},
        {"name": "seller", "type": "address"},
        {"name": "currentDeadline", "type": "uint256"},
        {"name": "newDeadline", "type": "uint256"},
        {"name": "partyRole", "type": "string"},
        {"name": "signer", "type": "address"},
        {"name": "nonce", "type": "string"},
        {"name": "deadline", "type": "uint256"},
    ]
}


class ConflictError(ValueError):
    """Raised when an operation conflicts with existing resource state (HTTP 409)."""
    pass


class NotFoundError(ValueError):
    """Raised when a requested resource is not found (HTTP 404)."""
    pass


class ConfigurationError(RuntimeError):
    """Raised when required deployment or service configuration is missing or invalid (HTTP 503)."""
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def resolve_effective_deal_or_offer_chain_id(
    deal: Optional[EscrowDeal],
    offer: Optional[Offer],
    settings: Optional[Any] = None,
) -> int:
    """
    Resolve effective chain ID consistently using precedence:
      deal.chain_id -> offer.chain_id -> settings.chain_id.

    Fails closed on unsupported chain IDs while preserving V3 fail-closed checks
    when `deal.chain_id` itself is required downstream.
    """
    if deal is not None and deal.chain_id is not None:
        cid = int(deal.chain_id)
    elif offer is not None and offer.chain_id is not None:
        cid = int(offer.chain_id)
    else:
        cfg = settings or get_settings()
        cid = int(cfg.chain_id)

    if cid not in SUPPORTED_CHAIN_IDS:
        raise UnsupportedChainError(f"Unsupported chain_id: {cid}")
    return cid


def _resolve_and_verify_v3_consent_terms(
    deal: EscrowDeal,
    chain_id: int,
    v3_addr: str,
    settings: Any,
) -> tuple[int, str]:
    """
    Resolve effective fee_bps and treasury_address for a V3 deal without Anvil fallbacks
    on Sepolia, and enforce live on-chain V3.treasury() / V3.feeBps() parity on Sepolia.
    """
    configured_fee = resolve_v3_platform_fee_bps(settings)
    configured_treasury = resolve_v3_treasury_address(chain_id, settings)

    fee_bps = int(deal.fee_bps) if deal.fee_bps is not None else configured_fee
    if deal.treasury_address:
        treasury_addr = Web3.to_checksum_address(deal.treasury_address)
    else:
        treasury_addr = configured_treasury

    if int(chain_id) == CHAIN_ID_SEPOLIA:
        authoritative_v3 = get_token_registry().get_v3_contract_address(CHAIN_ID_SEPOLIA)
        if Web3.to_checksum_address(v3_addr) != authoritative_v3:
            raise ValueError(
                f"Persisted Sepolia V3 contract address ({v3_addr}) does not match configured "
                f"Sepolia V3 contract ({authoritative_v3})."
            )
        if treasury_addr == ANVIL_DEFAULT_TREASURY_ADDRESS:
            raise ValueError(
                "Sepolia deal treasury address cannot use the local Anvil default treasury address."
            )
        if treasury_addr != configured_treasury:
            raise ValueError(
                f"Persisted Sepolia deal treasury ({treasury_addr}) does not match configured "
                f"Sepolia treasury ({configured_treasury})."
            )
        if fee_bps != configured_fee:
            raise ValueError(
                f"Persisted Sepolia deal fee_bps ({fee_bps}) does not match configured "
                f"platform_fee_bps ({configured_fee})."
            )
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=chain_id,
            v3_contract_address=authoritative_v3,
            expected_treasury=treasury_addr,
            expected_fee_bps=fee_bps,
        )

    return fee_bps, treasury_addr


def get_configured_v2_address(required: bool = False, chain_id: Optional[int] = None) -> Optional[str]:
    """
    Return checksummed CipherTradeEscrowV2 address if configured for `chain_id` (or `settings.chain_id`).
    Validates address format and raises ConfigurationError if configured but invalid.
    If required=True and address is missing or invalid, raises ConfigurationError.
    NEVER falls back to escrow_contract_address.
    """
    settings = get_settings()
    cid = int(chain_id if chain_id is not None else settings.chain_id)
    try:
        resolved = resolve_v2_contract_address(cid, settings)
    except ValueError as exc:
        raise ConfigurationError(
            f"Configured escrow_v2_contract_address is not a valid Ethereum address: {exc}"
        ) from exc
    if not resolved:
        if required:
            raise ConfigurationError(
                "CipherTradeEscrowV2 contract address is not configured. "
                "On-chain V2 deployment configuration is missing."
            )
        return None
    return resolved


def get_consent_eip712_domain(
    chain_id: int, contract_address: Optional[str] = None
) -> dict[str, Any]:
    """Return standard EIP-712 domain separator dictionary for agreement consent."""
    domain: dict[str, Any] = {
        "name": CONSENT_DOMAIN_NAME,
        "version": CONSENT_DOMAIN_VERSION,
        "chainId": int(chain_id),
    }
    if contract_address:
        domain["verifyingContract"] = Web3.to_checksum_address(contract_address)
    return domain


def get_consent_eip712_types(include_verifying_contract: bool = True) -> dict[str, list[dict[str, str]]]:
    """Return EIP-712 type definition for AgreementConsent."""
    domain_fields = [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
    ]
    if include_verifying_contract:
        domain_fields.append({"name": "verifyingContract", "type": "address"})

    return {
        "EIP712Domain": domain_fields,
        "AgreementConsent": CONSENT_EIP712_TYPES["AgreementConsent"],
    }


def verify_consent_signature_11_fields(
    *,
    agreement_hash: str,
    offer_id: str,
    deal_id: str,
    buyer_address: str,
    seller_address: str,
    amount_wei: int,
    delivery_deadline: int,
    party_role: str,
    signer_address: str,
    nonce: str,
    deadline: int,
    signature: str,
    chain_id: int,
    contract_address: Optional[str] = None,
) -> bool:
    """
    Verify an EIP-712 signature against the authoritative 11-field AgreementConsent schema.
    Returns True if the recovered signer matches signer_address; False otherwise.
    """
    domain = {
        "name": CONSENT_DOMAIN_NAME,
        "version": CONSENT_DOMAIN_VERSION,
        "chainId": int(chain_id),
    }
    domain_types = [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
    ]
    if contract_address:
        domain["verifyingContract"] = Web3.to_checksum_address(contract_address)
        domain_types.append({"name": "verifyingContract", "type": "address"})

    full_message = {
        "types": {
            "EIP712Domain": domain_types,
            "AgreementConsent": CONSENT_EIP712_TYPES["AgreementConsent"],
        },
        "primaryType": CONSENT_PRIMARY_TYPE,
        "domain": domain,
        "message": {
            "agreementHash": agreement_hash,
            "offerId": str(offer_id),
            "dealId": str(deal_id),
            "buyer": Web3.to_checksum_address(buyer_address),
            "seller": Web3.to_checksum_address(seller_address),
            "amount": int(amount_wei),
            "deliveryDeadline": int(delivery_deadline),
            "partyRole": str(party_role),
            "signer": Web3.to_checksum_address(signer_address),
            "nonce": str(nonce),
            "deadline": int(deadline),
        },
    }

    try:
        signable_bytes = encode_typed_data(full_message=full_message)
        recovered = Account.recover_message(signable_bytes, signature=signature)
        return Web3.to_checksum_address(recovered) == Web3.to_checksum_address(signer_address)
    except Exception as exc:
        logger.warning("Consent signature recovery failed: %s", exc)
        return False


def get_configured_v3_address(chain_id: Optional[int] = None, required: bool = False) -> Optional[str]:
    """Return checksummed CipherTradeEscrowV3 address if configured."""
    settings = get_settings()
    cid = chain_id or settings.chain_id
    try:
        registry = get_token_registry()
        return registry.get_v3_contract_address(cid)
    except Exception as exc:
        if required:
            raise ConfigurationError(f"CipherTradeEscrowV3 contract address is not configured: {exc}")
        return None


def get_consent_v3_eip712_domain(
    chain_id: int, contract_address: Optional[str] = None
) -> dict[str, Any]:
    """Return EIP-712 domain separator for V3 agreement consent."""
    domain: dict[str, Any] = {
        "name": CONSENT_DOMAIN_NAME,
        "version": CONSENT_DOMAIN_VERSION_V3,
        "chainId": int(chain_id),
    }
    if contract_address:
        domain["verifyingContract"] = Web3.to_checksum_address(contract_address)
    return domain


def get_consent_v3_eip712_types(include_verifying_contract: bool = True) -> dict[str, list[dict[str, str]]]:
    """Return EIP-712 type definition for V3 AgreementConsent."""
    domain_fields = [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
    ]
    if include_verifying_contract:
        domain_fields.append({"name": "verifyingContract", "type": "address"})

    return {
        "EIP712Domain": domain_fields,
        "AgreementConsent": CONSENT_EIP712_TYPES_V3["AgreementConsent"],
    }


def verify_consent_signature_v3(
    *,
    agreement_hash: str,
    previous_agreement_hash: str,
    agreement_version: int,
    offer_id: str,
    deal_id: str,
    buyer_address: str,
    seller_address: str,
    token_address: str,
    amount_base_units: int,
    fee_bps: int,
    treasury_address: str,
    delivery_deadline: int,
    party_role: str,
    signer_address: str,
    nonce: str,
    deadline: int,
    signature: str,
    chain_id: int,
    contract_address: Optional[str] = None,
) -> bool:
    """Verify an EIP-712 signature against the authoritative 16-field V3 AgreementConsent schema."""
    domain = {
        "name": CONSENT_DOMAIN_NAME,
        "version": CONSENT_DOMAIN_VERSION_V3,
        "chainId": int(chain_id),
    }
    domain_types = [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
    ]
    if contract_address:
        domain["verifyingContract"] = Web3.to_checksum_address(contract_address)
        domain_types.append({"name": "verifyingContract", "type": "address"})

    clean_prev = previous_agreement_hash.strip() if previous_agreement_hash else "0x" + "0" * 64
    if clean_prev.startswith("0x") or clean_prev.startswith("0X"):
        clean_prev = "0x" + clean_prev[2:].zfill(64)
    else:
        clean_prev = "0x" + clean_prev.zfill(64)

    full_message = {
        "types": {
            "EIP712Domain": domain_types,
            "AgreementConsent": CONSENT_EIP712_TYPES_V3["AgreementConsent"],
        },
        "primaryType": CONSENT_PRIMARY_TYPE,
        "domain": domain,
        "message": {
            "agreementHash": agreement_hash,
            "previousAgreementHash": clean_prev,
            "agreementVersion": int(agreement_version),
            "offerId": str(offer_id),
            "dealId": str(deal_id),
            "buyer": Web3.to_checksum_address(buyer_address),
            "seller": Web3.to_checksum_address(seller_address),
            "token": Web3.to_checksum_address(token_address),
            "amount": int(amount_base_units),
            "feeBps": int(fee_bps),
            "treasury": Web3.to_checksum_address(treasury_address),
            "deliveryDeadline": int(delivery_deadline),
            "partyRole": str(party_role),
            "signer": Web3.to_checksum_address(signer_address),
            "nonce": str(nonce),
            "deadline": int(deadline),
        },
    }

    try:
        signable_bytes = encode_typed_data(full_message=full_message)
        recovered = Account.recover_message(signable_bytes, signature=signature)
        return Web3.to_checksum_address(recovered) == Web3.to_checksum_address(signer_address)
    except Exception as exc:
        logger.warning("V3 consent signature recovery failed: %s", exc)
        return False


async def _resolve_offer_with_relations(
    db: AsyncSession, offer_id: uuid.UUID
) -> Offer:
    """Fetch Offer loaded with requirement and escrow_deal."""
    stmt = (
        select(Offer)
        .where(Offer.id == offer_id)
        .options(
            selectinload(Offer.requirement),
            selectinload(Offer.escrow_deal),
        )
    )
    offer = (await db.execute(stmt)).scalar_one_or_none()
    if offer is None:
        raise ValueError(f"Offer '{offer_id}' not found.")
    if offer.requirement is None:
        raise ValueError(f"Parent requirement for offer '{offer_id}' not found.")
    return offer


async def get_consent_status(
    db: AsyncSession,
    offer_id: uuid.UUID,
    deal_id: Optional[uuid.UUID] = None,
) -> ConsentStatusResponse:
    """
    Query the current cryptographic consent status for an offer / deal.
    """
    offer = await _resolve_offer_with_relations(db, offer_id)
    deal = None
    if deal_id is not None:
        deal = await db.get(EscrowDeal, deal_id)
    elif offer.escrow_deal is not None:
        deal = offer.escrow_deal
    else:
        stmt_d = select(EscrowDeal).where(EscrowDeal.offer_id == offer.id)
        deal = (await db.execute(stmt_d)).scalar_one_or_none()

    currency = (offer.currency or "ETH").strip().upper()
    effective_offer_chain = resolve_effective_deal_or_offer_chain_id(deal, offer)
    contract_version = escrow_service.resolve_contract_version(
        currency=currency,
        explicit_version=getattr(offer, "contract_version", None),
        deal_version=deal.contract_version if deal else None,
        chain_id=effective_offer_chain,
    )
    is_v3 = (contract_version == "v3")

    if is_v3 and deal is not None and deal.agreement_hash:
        authoritative_hash = deal.agreement_hash
        expected_hash = authoritative_hash.lower()
    else:
        _, authoritative_hash = agreement_service.generate_canonical_hash_for_entities(
            offer, offer.requirement
        )
        expected_hash = authoritative_hash.lower()

    # Query all recorded consents for this offer
    stmt = select(AgreementConsent).where(
        AgreementConsent.offer_id == offer.id,
        func.lower(AgreementConsent.agreement_hash) == expected_hash,
    )
    if is_v3 and deal is not None:
        stmt = stmt.where(AgreementConsent.deal_id == deal.id)

    consents = (await db.execute(stmt)).scalars().all()

    buyer_consent_record: Optional[AgreementConsent] = None
    seller_consent_record: Optional[AgreementConsent] = None

    for c in consents:
        if c.party_role == "buyer":
            buyer_consent_record = c
        elif c.party_role == "seller":
            seller_consent_record = c

    effective_deal_id = deal.id if deal else (deal_id or (offer.escrow_deal.id if offer.escrow_deal else None))
    buyer_consented = buyer_consent_record is not None
    seller_consented = seller_consent_record is not None
    both_consented = buyer_consented and seller_consented

    return ConsentStatusResponse(
        offer_id=offer.id,
        deal_id=effective_deal_id,
        agreement_hash=authoritative_hash,
        buyer_consented=buyer_consented,
        seller_consented=seller_consented,
        both_consented=both_consented,
        can_fund=both_consented,
        buyer_consent=ConsentPartyDetail(
            user_id=buyer_consent_record.user_id,
            wallet_address=buyer_consent_record.signer_wallet,
            signed_at=buyer_consent_record.created_at,
            chain_id=buyer_consent_record.chain_id,
            agreement_hash=buyer_consent_record.agreement_hash,
        ) if buyer_consent_record else None,
        seller_consent=ConsentPartyDetail(
            user_id=seller_consent_record.user_id,
            wallet_address=seller_consent_record.signer_wallet,
            signed_at=seller_consent_record.created_at,
            chain_id=seller_consent_record.chain_id,
            agreement_hash=seller_consent_record.agreement_hash,
        ) if seller_consent_record else None,
    )


async def create_consent_challenge(
    db: AsyncSession,
    user: User,
    offer_id: uuid.UUID,
    deal_id: Optional[uuid.UUID] = None,
) -> ConsentChallengeResponse:
    """
    Generate an authoritative EIP-712 agreement consent challenge for an authenticated user.
    For V3, binds to a stable persisted draft EscrowDeal UUID and exact canonical terms hash.
    """
    settings = get_settings()
    offer = await _resolve_offer_with_relations(db, offer_id)

    # 1. Offer must be in ACCEPTED status (or have an existing deal)
    if offer.status != OfferStatus.ACCEPTED and offer.escrow_deal is None:
        raise ValueError("Cryptographic agreement consent is only available for accepted offers.")

    # 2. Determine party role and verify user authorization
    party_role: str
    if user.id == offer.requirement.buyer_id:
        party_role = "buyer"
    elif user.id == offer.seller_id:
        party_role = "seller"
    else:
        raise PermissionError("Access denied: You are neither the buyer nor the seller of this offer.")

    # 3. User must have a verified wallet address linked to their account
    if not user.wallet_address:
        raise ValueError(
            "User does not have a verified wallet address linked to their account. "
            "Please complete wallet verification (SIWE) first."
        )

    try:
        user_wallet = Web3.to_checksum_address(user.wallet_address)
    except Exception:
        raise ValueError("User's registered wallet address is invalid.")

    # 4. Check if user has already consented to this offer
    stmt_existing = select(AgreementConsent).where(
        AgreementConsent.offer_id == offer.id,
        AgreementConsent.party_role == party_role,
    )
    existing_consent = (await db.execute(stmt_existing)).scalar_one_or_none()
    if existing_consent is not None:
        raise ConflictError(f"Consent has already been recorded for this {party_role}.")

    # 5. Resolve existing deal or create stable V3 draft deal
    deal = None
    if deal_id is not None:
        deal = await db.get(EscrowDeal, deal_id)
        if deal is None:
            raise ValueError(f"Deal '{deal_id}' not found.")
        if deal.offer_id != offer.id:
            raise ValueError(f"Deal '{deal_id}' does not belong to offer '{offer.id}'.")
    elif offer.escrow_deal is not None:
        deal = offer.escrow_deal
    else:
        stmt_d = select(EscrowDeal).where(EscrowDeal.offer_id == offer.id)
        deal = (await db.execute(stmt_d)).scalar_one_or_none()

    currency = (offer.currency or "ETH").strip().upper()
    effective_offer_chain = resolve_effective_deal_or_offer_chain_id(deal, offer, settings)
    contract_version = escrow_service.resolve_contract_version(
        currency=currency,
        explicit_version=getattr(offer, "contract_version", None),
        deal_version=deal.contract_version if deal else None,
        chain_id=effective_offer_chain,
    )
    is_v3 = (contract_version == "v3")

    registry = get_token_registry()

    # Look up buyer and seller wallets
    buyer = await db.get(User, offer.requirement.buyer_id)
    seller = await db.get(User, offer.seller_id)
    buyer_wallet = Web3.to_checksum_address(buyer.wallet_address) if buyer and buyer.wallet_address else None
    seller_wallet = Web3.to_checksum_address(seller.wallet_address) if seller and seller.wallet_address else None
    if not buyer_wallet or not seller_wallet:
        raise ValueError("Both buyer and seller must have verified wallet addresses linked before agreement consent can be generated.")

    if is_v3:
        # Stable V3 draft deal: retrieve or create once with single persisted UUID
        if deal is None:
            deal = await escrow_service.get_or_create_draft_deal(
                db, offer_id=offer.id, requesting_user=user
            )

        if deal.on_chain_state is not None:
            raise ConflictError("Deal has already been funded on-chain.")

        effective_deal_id = deal.id
        if deal.chain_id is None:
            raise ValueError(f"Persisted V3 deal '{deal.id}' is missing chain_id.")
        chain_id = deal.chain_id

        if not deal.contract_address or not Web3.is_address(deal.contract_address):
            raise ValueError(f"Persisted V3 deal '{deal.id}' is missing or has invalid contract_address.")
        v3_addr = Web3.to_checksum_address(deal.contract_address)

        # Authorize token funding eligibility and Sepolia treasury/fee parity on deal chain
        meta = registry.ensure_verified_for_funding(chain_id, currency)
        fee_bps, treasury_addr = _resolve_and_verify_v3_consent_terms(
            deal, chain_id, v3_addr, settings
        )
        amount_base_units_str = to_exact_uint256_str(deal.amount_base_units, field_name="amount_base_units")
        amount_base_units = int(amount_base_units_str)
        delivery_deadline = int(deal.deadline_ts)

        # Authoritative V3 canonical terms hash derived from persisted draft deal
        authoritative_hash = agreement_service.hash_v3_agreement_terms(
            deal_id=str(deal.id),
            agreement_version=deal.agreement_version or 1,
            previous_agreement_hash=deal.previous_agreement_hash or ("0x" + "0" * 64),
            offer_id=str(offer.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=deal.token_address or meta.token_address,
            amount_base_units=amount_base_units,
            fee_bps=fee_bps,
            treasury_address=treasury_addr,
            delivery_deadline=delivery_deadline,
        ).lower()

        if deal.agreement_hash and deal.agreement_hash.lower() != authoritative_hash:
            raise ValueError("Persisted deal agreement hash does not match authoritative terms hash.")
    else:
        chain_id = effective_offer_chain
        meta = registry.get_token(chain_id, currency)
        effective_deal_id = deal.id if deal else (deal_id or (offer.escrow_deal.id if offer.escrow_deal else None))
        delivery_deadline = int(offer.delivery_deadline)
        if offer.price_base_units:
            amount_base_units_str = to_exact_uint256_str(offer.price_base_units, field_name="price_base_units")
        else:
            raw_price = offer.price_eth if isinstance(offer.price_eth, Decimal) else Decimal(str(offer.price_eth))
            amount_base_units_str = to_exact_uint256_str(str(to_base_units(raw_price, meta.decimals)), field_name="amount")
        _, authoritative_hash = agreement_service.generate_canonical_hash_for_entities(
            offer, offer.requirement
        )
        authoritative_hash = authoritative_hash.lower()

    # 6. Generate single-use nonce and expiration deadline (10 minutes)
    nonce = secrets.token_hex(32)
    current_ts = int(time.time())
    deadline_ts = current_ts + 600

    # 7. Persist challenge
    challenge = AgreementConsentChallenge(
        offer_id=offer.id,
        deal_id=effective_deal_id,
        user_id=user.id,
        party_role=party_role,
        wallet_address=user_wallet,
        agreement_hash=authoritative_hash,
        chain_id=chain_id,
        nonce=nonce,
        deadline=deadline_ts,
    )
    db.add(challenge)
    await db.commit()

    # 8. Build EIP-712 payload
    if is_v3:
        domain = get_consent_v3_eip712_domain(chain_id, v3_addr)
        types = get_consent_v3_eip712_types()
        message = {
            "agreementHash": authoritative_hash,
            "previousAgreementHash": deal.previous_agreement_hash or ("0x" + "0" * 64),
            "agreementVersion": deal.agreement_version or 1,
            "offerId": str(offer.id),
            "dealId": str(effective_deal_id),
            "buyer": buyer_wallet,
            "seller": seller_wallet,
            "token": deal.token_address or meta.token_address,
            "amount": amount_base_units_str,
            "feeBps": fee_bps,
            "treasury": Web3.to_checksum_address(treasury_addr),
            "deliveryDeadline": delivery_deadline,
            "partyRole": party_role,
            "signer": user_wallet,
            "nonce": nonce,
            "deadline": deadline_ts,
        }
    else:
        if contract_version == "v1":
            contract_addr = resolve_v1_contract_address(chain_id, settings)
        else:
            contract_addr = get_configured_v2_address(required=True, chain_id=chain_id)
        domain = get_consent_eip712_domain(chain_id, contract_addr)
        types = get_consent_eip712_types()
        message = {
            "agreementHash": authoritative_hash,
            "offerId": str(offer.id),
            "dealId": str(effective_deal_id) if effective_deal_id else "",
            "buyer": buyer_wallet,
            "seller": seller_wallet,
            "amount": amount_base_units_str,
            "deliveryDeadline": delivery_deadline,
            "partyRole": party_role,
            "signer": user_wallet,
            "nonce": nonce,
            "deadline": deadline_ts,
        }

    return ConsentChallengeResponse(
        domain=domain,
        types=types,
        primary_type=CONSENT_PRIMARY_TYPE,
        message=message,
        nonce=nonce,
        deadline=deadline_ts,
    )


async def verify_and_record_consent(
    db: AsyncSession,
    user: User,
    offer_id: uuid.UUID,
    nonce: Union[str, ConsentVerifyRequest],
    signature: Optional[Union[str, uuid.UUID]] = None,
    deal_id: Optional[uuid.UUID] = None,
) -> ConsentVerifyResponse:
    """
    Atomically verify an EIP-712 agreement consent signature, consume the challenge nonce,
    and persist the cryptographic consent record.
    """
    if hasattr(nonce, "signature") and (hasattr(nonce, "nonce") or hasattr(nonce, "challenge_id")):
        req_obj = nonce
        actual_deal_id = deal_id if deal_id is not None else (signature if isinstance(signature, uuid.UUID) else None)
        signature = req_obj.signature
        nonce = req_obj.nonce or req_obj.challenge_id
        deal_id = actual_deal_id

    if isinstance(signature, str) and len(signature) == 130 and not signature.startswith("0x"):
        signature = "0x" + signature

    settings = get_settings()

    # 1. Format checks
    if not isinstance(nonce, str) or len(nonce) != 64:
        raise ValueError("Invalid challenge nonce format.")
    if not isinstance(signature, str) or not signature.startswith("0x") or len(signature) != 132:
        raise ValueError("Invalid signature format. Expected 0x followed by 130 hex characters.")

    # 2. Check user wallet
    if not user.wallet_address:
        raise ValueError("User does not have a verified wallet address linked to their account.")
    try:
        user_wallet = Web3.to_checksum_address(user.wallet_address)
    except Exception:
        raise ValueError("User's registered wallet address is invalid.")

    # 3. Atomically consume challenge nonce
    now_dt = _now()
    current_ts = int(now_dt.timestamp())

    stmt_consume = (
        update(AgreementConsentChallenge)
        .where(
            AgreementConsentChallenge.nonce == nonce,
            AgreementConsentChallenge.user_id == user.id,
            AgreementConsentChallenge.offer_id == offer_id,
            AgreementConsentChallenge.used_at.is_(None),
            AgreementConsentChallenge.deadline >= current_ts,
        )
        .values(used_at=now_dt)
        .returning(AgreementConsentChallenge)
    )
    result = await db.execute(stmt_consume)
    challenge = result.scalar_one_or_none()

    if challenge is None:
        # Determine exact failure reason for clear audit logging
        stmt_check = select(AgreementConsentChallenge).where(
            AgreementConsentChallenge.nonce == nonce
        )
        existing_ch = (await db.execute(stmt_check)).scalar_one_or_none()
        if existing_ch is None:
            raise ValueError("Consent challenge nonce not found or invalid.")
        if existing_ch.user_id != user.id:
            raise PermissionError("Consent challenge was issued to a different user.")
        if existing_ch.offer_id != offer_id:
            raise ValueError("Consent challenge was issued for a different offer.")
        if existing_ch.used_at is not None:
            raise ValueError("Consent challenge nonce has already been consumed (replay attempt).")
        if existing_ch.deadline < current_ts:
            raise ValueError("Consent challenge has expired. Please request a new challenge.")
        raise ValueError("Invalid consent challenge.")

    # 4. Verify wallet address match
    if Web3.to_checksum_address(challenge.wallet_address) != user_wallet:
        raise ValueError("Challenge wallet address does not match user's current registered wallet.")

    # 5. Verify agreement hash has not drifted
    offer = await _resolve_offer_with_relations(db, offer_id)
    target_deal_id = challenge.deal_id or deal_id
    deal = None
    if target_deal_id:
        deal = await db.get(EscrowDeal, target_deal_id)

    currency = (offer.currency or "ETH").strip().upper()
    effective_offer_chain = resolve_effective_deal_or_offer_chain_id(deal, offer, settings)
    contract_version = escrow_service.resolve_contract_version(
        currency=currency,
        explicit_version=getattr(offer, "contract_version", None),
        deal_version=deal.contract_version if deal else None,
        chain_id=effective_offer_chain,
    )
    is_v3 = (contract_version == "v3")

    if is_v3:
        if deal is None:
            raise ValueError("V3 consent verification requires an associated persisted deal.")
        if deal.chain_id is None:
            raise ValueError(f"Persisted V3 deal '{deal.id}' is missing chain_id.")
        if not deal.contract_address or not Web3.is_address(deal.contract_address):
            raise ValueError(f"Persisted V3 deal '{deal.id}' is missing or has invalid contract_address.")
        expected_chain_id = deal.chain_id
        v3_addr = Web3.to_checksum_address(deal.contract_address)
        chain_id = deal.chain_id
    else:
        expected_chain_id = effective_offer_chain
        chain_id = challenge.chain_id or expected_chain_id
        v3_addr = None

    registry = get_token_registry()
    meta = registry.get_token(chain_id, currency)

    buyer = await db.get(User, offer.requirement.buyer_id)
    seller = await db.get(User, offer.seller_id)
    buyer_wallet = Web3.to_checksum_address(buyer.wallet_address) if buyer and buyer.wallet_address else None
    seller_wallet = Web3.to_checksum_address(seller.wallet_address) if seller and seller.wallet_address else None
    if not buyer_wallet or not seller_wallet:
        raise ValueError("Both buyer and seller must have verified wallet addresses linked.")

    if is_v3:
        assert v3_addr is not None
        fee_bps, treasury_addr = _resolve_and_verify_v3_consent_terms(
            deal, chain_id, v3_addr, settings
        )
        amount_base_units_str = to_exact_uint256_str(deal.amount_base_units, field_name="amount_base_units")
        amount_base_units = int(amount_base_units_str)
        delivery_deadline = int(deal.deadline_ts)

        current_authoritative_hash = agreement_service.hash_v3_agreement_terms(
            deal_id=str(deal.id),
            agreement_version=deal.agreement_version or 1,
            previous_agreement_hash=deal.previous_agreement_hash or ("0x" + "0" * 64),
            offer_id=str(offer.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=deal.token_address or meta.token_address,
            amount_base_units=amount_base_units,
            fee_bps=fee_bps,
            treasury_address=treasury_addr,
            delivery_deadline=delivery_deadline,
        ).lower()
    else:
        delivery_deadline = int(offer.delivery_deadline)
        amount_base_units = int(offer.price_base_units) if offer.price_base_units else int(to_base_units(offer.price_eth, meta.decimals))
        _, current_authoritative_hash = agreement_service.generate_canonical_hash_for_entities(
            offer, offer.requirement
        )
        current_authoritative_hash = current_authoritative_hash.lower()

    if challenge.agreement_hash.lower() != current_authoritative_hash.lower():
        raise ValueError(
            "Agreement terms have changed since this challenge was created. "
            "Please review the updated agreement terms."
        )

    # 6. Verify chain ID
    if challenge.chain_id != expected_chain_id:
        raise ValueError(
            f"Chain ID mismatch. Challenge was issued for chain {challenge.chain_id}, but expected chain {expected_chain_id}."
        )

    # 7. Reconstruct EIP-712 structured data and recover signer
    if is_v3:
        recovered_ok = verify_consent_signature_v3(
            agreement_hash=challenge.agreement_hash,
            previous_agreement_hash=deal.previous_agreement_hash or ("0x" + "0" * 64),
            agreement_version=deal.agreement_version or 1,
            offer_id=str(challenge.offer_id),
            deal_id=str(deal.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=deal.token_address or meta.token_address,
            amount_base_units=amount_base_units,
            fee_bps=fee_bps,
            treasury_address=treasury_addr,
            delivery_deadline=delivery_deadline,
            party_role=challenge.party_role,
            signer_address=challenge.wallet_address,
            nonce=challenge.nonce,
            deadline=challenge.deadline,
            signature=signature,
            chain_id=challenge.chain_id,
            contract_address=v3_addr,
        )
        if not recovered_ok:
            raise ValueError(
                "Cryptographic signature mismatch. Signature is invalid for V3 AgreementConsent (recovered signer does not match expected signer)."
            )
    else:
        if contract_version == "v1":
            raw_verifying = resolve_v1_contract_address(chain_id, settings)
            if not raw_verifying:
                raise ConfigurationError(
                    f"Legacy verifying contract address is not configured for chain {chain_id}."
                )
        else:
            raw_verifying = get_configured_v2_address(required=True, chain_id=chain_id)
            assert raw_verifying is not None
        verifying_contract = Web3.to_checksum_address(raw_verifying)

        eip712_full_message = {
            "types": get_consent_eip712_types(),
            "primaryType": CONSENT_PRIMARY_TYPE,
            "domain": {
                "name": CONSENT_DOMAIN_NAME,
                "version": CONSENT_DOMAIN_VERSION,
                "chainId": challenge.chain_id,
                "verifyingContract": verifying_contract,
            },
            "message": {
                "agreementHash": challenge.agreement_hash,
                "offerId": str(challenge.offer_id),
                "dealId": str(challenge.deal_id) if challenge.deal_id else "",
                "buyer": buyer_wallet,
                "seller": seller_wallet,
                "amount": amount_base_units,
                "deliveryDeadline": delivery_deadline,
                "partyRole": challenge.party_role,
                "signer": challenge.wallet_address,
                "nonce": challenge.nonce,
                "deadline": challenge.deadline,
            },
        }

        try:
            signable_bytes = encode_typed_data(full_message=eip712_full_message)
            recovered_address = Account.recover_message(signable_bytes, signature=signature)
        except Exception as exc:
            logger.warning("EIP-712 signature recovery failed: %s", exc)
            raise ValueError(f"Invalid EIP-712 signature: {exc}")

        if Web3.to_checksum_address(recovered_address) != user_wallet:
            raise ValueError(
                f"Cryptographic signature mismatch. Recovered signer ({recovered_address}) "
                f"does not match registered wallet ({user_wallet})."
            )

    # 8. Persist verified consent record
    consent = AgreementConsent(
        offer_id=challenge.offer_id,
        deal_id=deal.id if deal else (challenge.deal_id or deal_id),
        user_id=user.id,
        party_role=challenge.party_role,
        signer_wallet=user_wallet,
        agreement_hash=challenge.agreement_hash,
        chain_id=challenge.chain_id,
        nonce=challenge.nonce,
        signature=signature,
        deadline=challenge.deadline,
        agreement_version=(deal.agreement_version if deal else 1),
        token_address=(deal.token_address if deal else None),
        amount_base_units=(str(deal.amount_base_units) if deal and deal.amount_base_units else None),
        fee_bps=(deal.fee_bps if deal else None),
        treasury_address=(deal.treasury_address if deal else None),
        previous_agreement_hash=(deal.previous_agreement_hash if deal else None),
        created_at=now_dt,
    )
    db.add(consent)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(f"Consent has already been recorded for {challenge.party_role}.")

    # 9. Query updated mutual consent status
    both_consented = await check_both_parties_consented(
        db, challenge.offer_id, challenge.agreement_hash, deal_id=deal.id if deal else None
    )

    return ConsentVerifyResponse(
        status="success",
        offer_id=challenge.offer_id,
        deal_id=deal.id if deal else (challenge.deal_id or deal_id),
        party_role=challenge.party_role,
        signer_wallet=user_wallet,
        agreement_hash=challenge.agreement_hash,
        both_consented=both_consented,
        can_fund=both_consented,
    )


async def check_both_parties_consented(
    db: AsyncSession,
    offer_id: uuid.UUID,
    agreement_hash: str,
    deal_id: Optional[uuid.UUID] = None,
) -> bool:
    """
    Check if both buyer and seller have valid recorded consents for the specified agreement hash.
    Also validates that the recorded signer wallets match the current registered wallets and that
    consents belong to the same immutable agreement and deal identity.
    """
    if not agreement_hash.startswith("0x"):
        expected_hash = "0x" + agreement_hash.lower()
    else:
        expected_hash = agreement_hash.lower()

    offer = await _resolve_offer_with_relations(db, offer_id)

    # Load users
    buyer = await db.get(User, offer.requirement.buyer_id)
    seller = await db.get(User, offer.seller_id)

    if not buyer or not buyer.wallet_address or not seller or not seller.wallet_address:
        return False

    stmt = select(AgreementConsent).where(
        AgreementConsent.offer_id == offer_id,
        func.lower(AgreementConsent.agreement_hash) == expected_hash,
    )
    if deal_id is not None:
        stmt = stmt.where(AgreementConsent.deal_id == deal_id)

    consents = (await db.execute(stmt)).scalars().all()

    buyer_consent = next((c for c in consents if c.party_role == "buyer"), None)
    seller_consent = next((c for c in consents if c.party_role == "seller"), None)

    if buyer_consent is None or seller_consent is None:
        return False

    # Verify signer wallets match current registered user wallets
    buyer_wallet_match = (
        Web3.to_checksum_address(buyer_consent.signer_wallet)
        == Web3.to_checksum_address(buyer.wallet_address)
    )
    seller_wallet_match = (
        Web3.to_checksum_address(seller_consent.signer_wallet)
        == Web3.to_checksum_address(seller.wallet_address)
    )

    if not (buyer_wallet_match and seller_wallet_match):
        return False

    # Multi-token V3 invariants: both consents must be bound to the exact same deal and terms
    if buyer_consent.deal_id or seller_consent.deal_id:
        if buyer_consent.deal_id != seller_consent.deal_id:
            return False
    if buyer_consent.chain_id and seller_consent.chain_id:
        if buyer_consent.chain_id != seller_consent.chain_id:
            return False
    if buyer_consent.agreement_version != seller_consent.agreement_version:
        return False
    if buyer_consent.token_address and seller_consent.token_address:
        if Web3.to_checksum_address(buyer_consent.token_address) != Web3.to_checksum_address(seller_consent.token_address):
            return False
    if buyer_consent.amount_base_units and seller_consent.amount_base_units:
        if str(buyer_consent.amount_base_units) != str(seller_consent.amount_base_units):
            return False

    return True


async def get_contract_funding_payload(
    db: AsyncSession,
    arg1: Any = None,
    arg2: Any = None,
    deal_id: Optional[uuid.UUID] = None,
    caller: Optional[User] = None,
) -> ContractFundingPayloadResponse:
    """
    Construct a validated, contract-ready dual-consent funding payload for CipherTradeEscrowV2/V3.
    """
    if caller is not None:
        target_deal_id = deal_id if deal_id is not None else (arg1 if isinstance(arg1, uuid.UUID) else None)
    elif isinstance(arg1, User):
        caller = arg1
        target_deal_id = deal_id if deal_id is not None else (arg2 if isinstance(arg2, uuid.UUID) else None)
    else:
        target_deal_id = arg1 if arg1 is not None else deal_id
        caller = arg2

    settings = get_settings()

    # 1. Retrieve authoritative deal
    stmt = (
        select(EscrowDeal)
        .where(EscrowDeal.id == target_deal_id)
        .options(
            selectinload(EscrowDeal.offer).selectinload(Offer.requirement),
            selectinload(EscrowDeal.buyer),
            selectinload(EscrowDeal.seller),
        )
    )
    deal = (await db.execute(stmt)).scalar_one_or_none()
    if deal is None:
        raise NotFoundError(f"Escrow deal '{deal_id}' not found.")

    offer = deal.offer
    if offer is None or offer.requirement is None:
        raise ValueError("Associated offer or requirement not found for deal.")

    is_v3 = False
    if deal.contract_version == "v3" or deal.token_symbol != "ETH":
        is_v3 = True

    registry = get_token_registry()
    if is_v3:
        if deal.chain_id is None:
            raise ValueError(f"Persisted V3 deal '{deal.id}' is missing chain_id.")
        chain_id = deal.chain_id
        if not deal.contract_address or not Web3.is_address(deal.contract_address):
            raise ValueError(f"Persisted V3 deal '{deal.id}' is missing or has invalid contract_address.")
        v3_address = Web3.to_checksum_address(deal.contract_address)
        target_contract_address = v3_address

        # Part B: Authorize funding eligibility before issuing funding payload
        meta = registry.ensure_verified_for_funding(chain_id, deal.token_symbol)
    else:
        chain_id = resolve_effective_deal_or_offer_chain_id(deal, offer, settings)
        meta = registry.get_token(chain_id, deal.token_symbol)
        v2_address = get_configured_v2_address(required=True, chain_id=chain_id)
        assert v2_address is not None
        target_contract_address = v2_address

    # 2. Check authorization
    if caller.id != deal.buyer_id and caller.id != deal.seller_id:
        raise PermissionError("Access denied: You are not a participant in this deal.")

    if caller.id != deal.buyer_id:
        raise PermissionError("Access denied: Only the buyer can retrieve the funding-ready contract payload.")

    # Buyer wallet ownership check
    if not deal.buyer.wallet_address:
        raise ValueError("Buyer does not have a verified wallet address linked to their account.")
    if not caller.wallet_address or Web3.to_checksum_address(caller.wallet_address) != Web3.to_checksum_address(deal.buyer.wallet_address):
        raise ValueError("Caller wallet does not match registered buyer wallet.")

    if not deal.seller.wallet_address:
        raise ValueError("Seller does not have a verified wallet address linked to their account.")

    # On-chain state check
    if deal.on_chain_state is not None:
        raise ConflictError("Deal has already been funded on-chain.")

    # 3. Retrieve canonical agreement and hash
    if is_v3:
        authoritative_hash = deal.agreement_hash
        expected_hash = authoritative_hash.lower()
    else:
        _, authoritative_hash = agreement_service.generate_canonical_hash_for_entities(
            offer, offer.requirement, deal_id=deal.id
        )
        expected_hash = authoritative_hash.lower()

    if deal.agreement_hash and deal.agreement_hash.lower() != expected_hash:
        raise ValueError("Deal agreement hash does not match canonical agreement hash.")

    # 4. Retrieve buyer's and seller's verified consents
    stmt_consents = select(AgreementConsent).where(
        AgreementConsent.offer_id == deal.offer_id,
        func.lower(AgreementConsent.agreement_hash) == expected_hash,
    )
    consents = (await db.execute(stmt_consents)).scalars().all()

    buyer_consent = next((c for c in consents if c.party_role == "buyer"), None)
    seller_consent = next((c for c in consents if c.party_role == "seller"), None)

    if buyer_consent is None:
        raise ConflictError("Buyer has not provided agreement consent.")
    if seller_consent is None:
        raise ConflictError("Seller has not provided agreement consent.")

    # 5. Confirm parties belong to same deal
    if buyer_consent.user_id != deal.buyer_id:
        raise ValueError("Buyer consent user does not match deal buyer.")
    if seller_consent.user_id != deal.seller_id:
        raise ValueError("Seller consent user does not match deal seller.")

    # 6. Confirm agreement hash
    if buyer_consent.agreement_hash.lower() != expected_hash or seller_consent.agreement_hash.lower() != expected_hash:
        raise ValueError("Consent agreement hash does not match authoritative agreement terms.")

    # 7. Confirm offer ID and deal ID match
    if buyer_consent.offer_id != deal.offer_id or seller_consent.offer_id != deal.offer_id:
        raise ValueError("Consent offer ID does not match authoritative deal offer ID.")

    if buyer_consent.deal_id and buyer_consent.deal_id != deal.id:
        raise ValueError("Buyer consent deal ID does not match authoritative deal ID.")
    if seller_consent.deal_id and seller_consent.deal_id != deal.id:
        raise ValueError("Seller consent deal ID does not match authoritative deal ID.")

    # 8. Confirm signing wallets match current registered user wallets
    buyer_wallet = Web3.to_checksum_address(deal.buyer.wallet_address)
    seller_wallet = Web3.to_checksum_address(deal.seller.wallet_address)

    if Web3.to_checksum_address(buyer_consent.signer_wallet) != buyer_wallet:
        raise ValueError("Buyer consent signer wallet does not match registered buyer wallet.")
    if Web3.to_checksum_address(seller_consent.signer_wallet) != seller_wallet:
        raise ValueError("Seller consent signer wallet does not match registered seller wallet.")

    # 9. Confirm deadlines are still valid
    current_ts = int(time.time())
    if buyer_consent.deadline < current_ts:
        raise ValueError("Buyer consent has expired. Fresh consent is required before contract funding.")
    if seller_consent.deadline < current_ts:
        raise ValueError("Seller consent has expired. Fresh consent is required before contract funding.")

    # 10. Confirm nonces match actual stored challenges
    stmt_b_ch = select(AgreementConsentChallenge).where(
        AgreementConsentChallenge.nonce == buyer_consent.nonce,
        AgreementConsentChallenge.offer_id == deal.offer_id,
        AgreementConsentChallenge.user_id == deal.buyer_id,
    )
    b_ch = (await db.execute(stmt_b_ch)).scalar_one_or_none()
    if b_ch is None:
        raise ValueError("Authoritative challenge for buyer consent nonce not found.")
    if b_ch.used_at is None:
        raise ValueError("Buyer consent challenge was never completed.")

    stmt_s_ch = select(AgreementConsentChallenge).where(
        AgreementConsentChallenge.nonce == seller_consent.nonce,
        AgreementConsentChallenge.offer_id == deal.offer_id,
        AgreementConsentChallenge.user_id == deal.seller_id,
    )
    s_ch = (await db.execute(stmt_s_ch)).scalar_one_or_none()
    if s_ch is None:
        raise ValueError("Authoritative challenge for seller consent nonce not found.")
    if s_ch.used_at is None:
        raise ValueError("Seller consent challenge was never completed.")

    # Confirm neither consent was superseded by a newer challenge
    stmt_newer_b = select(AgreementConsentChallenge).where(
        AgreementConsentChallenge.offer_id == deal.offer_id,
        AgreementConsentChallenge.user_id == deal.buyer_id,
        AgreementConsentChallenge.created_at > buyer_consent.created_at,
    )
    if (await db.execute(stmt_newer_b)).scalars().first() is not None:
        raise ValueError("Buyer consent has been superseded by a newer consent challenge.")

    stmt_newer_s = select(AgreementConsentChallenge).where(
        AgreementConsentChallenge.offer_id == deal.offer_id,
        AgreementConsentChallenge.user_id == deal.seller_id,
        AgreementConsentChallenge.created_at > seller_consent.created_at,
    )
    if (await db.execute(stmt_newer_s)).scalars().first() is not None:
        raise ValueError("Seller consent has been superseded by a newer consent challenge.")

    # 11. Check chain ID
    if buyer_consent.chain_id != chain_id:
        raise ValueError(f"Buyer consent was issued for chain {buyer_consent.chain_id}, expected {chain_id}.")
    if seller_consent.chain_id != chain_id:
        raise ValueError(f"Seller consent was issued for chain {seller_consent.chain_id}, expected {chain_id}.")

    # 12. Cryptographic signature verification
    amount_base_units = int(deal.amount_base_units) if deal.amount_base_units else int(to_base_units(deal.amount_eth, meta.decimals))
    delivery_deadline = int(deal.deadline_ts)

    if is_v3:
        fee_bps, treasury_addr = _resolve_and_verify_v3_consent_terms(
            deal, chain_id, v3_address, settings
        )
        token_addr = deal.token_address or meta.token_address
        prev_hash = deal.previous_agreement_hash or ("0x" + "0" * 64)
        ver = deal.agreement_version or 1

        b_ok = verify_consent_signature_v3(
            agreement_hash=deal.agreement_hash,
            previous_agreement_hash=prev_hash,
            agreement_version=ver,
            offer_id=str(deal.offer_id),
            deal_id=str(deal.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=token_addr,
            amount_base_units=amount_base_units,
            fee_bps=fee_bps,
            treasury_address=treasury_addr,
            delivery_deadline=delivery_deadline,
            party_role="buyer",
            signer_address=buyer_wallet,
            nonce=buyer_consent.nonce,
            deadline=buyer_consent.deadline,
            signature=buyer_consent.signature,
            chain_id=buyer_consent.chain_id,
            contract_address=v3_address,
        )
        if not b_ok:
            raise ValueError("Buyer signature is invalid or incompatible with the V3 AgreementConsent schema. Please provide fresh consent.")

        s_ok = verify_consent_signature_v3(
            agreement_hash=deal.agreement_hash,
            previous_agreement_hash=prev_hash,
            agreement_version=ver,
            offer_id=str(deal.offer_id),
            deal_id=str(deal.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=token_addr,
            amount_base_units=amount_base_units,
            fee_bps=fee_bps,
            treasury_address=treasury_addr,
            delivery_deadline=delivery_deadline,
            party_role="seller",
            signer_address=seller_wallet,
            nonce=seller_consent.nonce,
            deadline=seller_consent.deadline,
            signature=seller_consent.signature,
            chain_id=seller_consent.chain_id,
            contract_address=v3_address,
        )
        if not s_ok:
            raise ValueError("Seller signature is invalid or incompatible with the V3 AgreementConsent schema. Please provide fresh consent.")

        agreement_payload = CommercialAgreementV3Payload(
            agreementHash=deal.agreement_hash,
            previousAgreementHash=prev_hash,
            agreementVersion=ver,
            offerId=str(deal.offer_id),
            dealId=str(deal.id),
            buyer=buyer_wallet,
            seller=seller_wallet,
            token=token_addr,
            amount=str(amount_base_units),
            feeBps=fee_bps,
            treasury=Web3.to_checksum_address(treasury_addr),
            deliveryDeadline=delivery_deadline,
        )
    else:
        b_ok = verify_consent_signature_11_fields(
            agreement_hash=authoritative_hash,
            offer_id=str(deal.offer_id),
            deal_id=str(deal.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            amount_wei=amount_base_units,
            delivery_deadline=delivery_deadline,
            party_role="buyer",
            signer_address=buyer_wallet,
            nonce=buyer_consent.nonce,
            deadline=buyer_consent.deadline,
            signature=buyer_consent.signature,
            chain_id=buyer_consent.chain_id,
            contract_address=target_contract_address,
        )
        if not b_ok:
            raise ValueError("Buyer signature is invalid or incompatible with the approved 11-field AgreementConsent schema. Please provide fresh consent.")

        s_ok = verify_consent_signature_11_fields(
            agreement_hash=authoritative_hash,
            offer_id=str(deal.offer_id),
            deal_id=str(deal.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            amount_wei=amount_base_units,
            delivery_deadline=delivery_deadline,
            party_role="seller",
            signer_address=seller_wallet,
            nonce=seller_consent.nonce,
            deadline=seller_consent.deadline,
            signature=seller_consent.signature,
            chain_id=seller_consent.chain_id,
            contract_address=target_contract_address,
        )
        if not s_ok:
            raise ValueError("Seller signature is invalid or incompatible with the approved 11-field AgreementConsent schema. Please provide fresh consent.")

        agreement_payload = CommercialAgreementPayload(
            agreementHash=authoritative_hash,
            offerId=str(deal.offer_id),
            dealId=str(deal.id),
            buyer=buyer_wallet,
            seller=seller_wallet,
            amount=str(amount_base_units),
            deliveryDeadline=delivery_deadline,
        )

    # 14. Construct PartyConsentProof payloads
    buyer_proof_payload = PartyConsentProofPayload(
        nonce=buyer_consent.nonce,
        deadline=buyer_consent.deadline,
        signature=buyer_consent.signature,
    )

    seller_proof_payload = PartyConsentProofPayload(
        nonce=seller_consent.nonce,
        deadline=seller_consent.deadline,
        signature=seller_consent.signature,
    )

    # 15. Return complete contract-ready payload
    return ContractFundingPayloadResponse(
        deal_id=deal.id,
        agreement=agreement_payload,
        buyerConsent=buyer_proof_payload,
        sellerConsent=seller_proof_payload,
        contract_address=target_contract_address,
        contract_version="v3" if is_v3 else "v2",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Phase 6.2.2.3.7: Pre-Funding Agreement Amendment & Post-Funding Extension
# ─────────────────────────────────────────────────────────────────────────────

def get_deadline_extension_eip712_domain(
    chain_id: int, contract_address: str
) -> dict[str, Any]:
    return {
        "name": CONSENT_DOMAIN_NAME,
        "version": CONSENT_DOMAIN_VERSION_V3,
        "chainId": chain_id,
        "verifyingContract": Web3.to_checksum_address(contract_address),
    }


def verify_deadline_extension_signature(
    chain_deal_id: int,
    deal_uuid_hash: str,
    agreement_hash: str,
    buyer_address: str,
    seller_address: str,
    current_deadline: int,
    new_deadline: int,
    party_role: str,
    signer_address: str,
    nonce: str,
    deadline: int,
    signature: str,
    chain_id: int,
    contract_address: str,
) -> bool:
    """
    Cryptographically verify EIP-712 typed-data signature for DeadlineExtension.
    """
    clean_sig = signature.strip()
    if not clean_sig.startswith("0x"):
        clean_sig = "0x" + clean_sig
    if len(clean_sig) != 132:
        return False

    buyer_chk = Web3.to_checksum_address(buyer_address)
    seller_chk = Web3.to_checksum_address(seller_address)
    signer_chk = Web3.to_checksum_address(signer_address)
    contract_chk = Web3.to_checksum_address(contract_address)

    message = {
        "chainDealId": int(chain_deal_id),
        "dealUuidHash": deal_uuid_hash.lower(),
        "agreementHash": agreement_hash.lower(),
        "buyer": buyer_chk,
        "seller": seller_chk,
        "currentDeadline": int(current_deadline),
        "newDeadline": int(new_deadline),
        "partyRole": str(party_role).strip(),
        "signer": signer_chk,
        "nonce": str(nonce).strip(),
        "deadline": int(deadline),
    }

    full_typed_data = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "DeadlineExtension": DEADLINE_EXTENSION_EIP712_TYPES["DeadlineExtension"],
        },
        "primaryType": "DeadlineExtension",
        "domain": get_deadline_extension_eip712_domain(chain_id, contract_chk),
        "message": message,
    }

    try:
        signable_msg = encode_typed_data(full_message=full_typed_data)
        recovered_address = Account.recover_message(signable_msg, signature=clean_sig)
        return recovered_address.lower() == signer_chk.lower()
    except Exception as exc:
        logger.warning("Deadline extension signature verification failed: %s", exc)
        return False


def _extract_field(obj: Any, key: str, default: Any = None) -> Any:
    """Safely extract a field from a dict, AttributeDict, or object."""
    if obj is None:
        return default
    if isinstance(obj, dict) or hasattr(obj, "get"):
        try:
            return obj.get(key, default)
        except Exception:
            pass
    return getattr(obj, key, default)


def _bytes32_to_hex(val: Any) -> str:
    """Normalize a 32-byte value (bytes, HexBytes, or hex str) to lowercase 0x-prefixed 64-hex."""
    if isinstance(val, (bytes, bytearray)):
        return "0x" + bytes(val).hex().lower().zfill(64)
    if hasattr(val, "hex"):
        raw = val.hex()
        clean = raw[2:] if raw.lower().startswith("0x") else raw
        return "0x" + clean.lower().zfill(64)
    s = str(val).strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    return "0x" + s.zfill(64)


def _validate_tx_hash(tx_hash: Optional[str]) -> str:
    """Validate 0x-prefixed 64-hex transaction hash format and return normalized lowercase string."""
    if not isinstance(tx_hash, str):
        raise ValueError("Transaction hash is required and must be a hex string.")
    cleaned = tx_hash.strip()
    if not escrow_service.TX_HASH_REGEX.match(cleaned):
        raise ValueError("Invalid transaction hash format. Expected 0x followed by 64 hex characters.")
    return cleaned.lower()


async def _ensure_sqlite_outer_transaction(db: AsyncSession) -> str:
    """Ensure SQLite begins an outer transaction before entering begin_nested() savepoints."""
    conn = await db.connection()
    dialect_name = conn.dialect.name
    if dialect_name == "sqlite":
        try:
            await db.execute(text("BEGIN"))
        except OperationalError as err:
            if "cannot start a transaction within a transaction" not in str(err).lower():
                raise
    return dialect_name


def _is_amendment_version_uniqueness_collision(exc: IntegrityError, dialect_name: str) -> bool:
    """
    Strictly classify whether an IntegrityError was caused by the unique constraint
    on (agreement_amendments.deal_id, agreement_amendments.agreement_version).
    Fails closed on any unrelated constraint or unknown dialect.
    """
    orig = getattr(exc, "orig", None)
    if orig is None:
        return False

    if dialect_name == "sqlite":
        errorname = getattr(orig, "sqlite_errorname", None)
        errorcode = getattr(orig, "sqlite_errorcode", None)
        if errorname is not None and errorname != "SQLITE_CONSTRAINT_UNIQUE":
            return False
        if errorcode is not None and errorcode not in (19, 2067):
            return False
        msg = str(orig).lower()
        if "unique constraint failed:" in msg:
            target = msg.split("unique constraint failed:")[-1].strip()
            cols = {c.strip() for c in target.split(",")}
            if cols == {"agreement_amendments.deal_id", "agreement_amendments.agreement_version"}:
                return True
        return False

    elif dialect_name in ("postgresql", "asyncpg"):
        return escrow_service._matches_postgres_unique_constraint(
            exc,
            ("uq_amendment_deal_version",),
        )

    return False


async def _ensure_tx_hash_unused(
    db: AsyncSession,
    clean_tx_hash: str,
    *,
    exclude_amendment_id: Optional[uuid.UUID] = None,
    exclude_extension_id: Optional[uuid.UUID] = None,
) -> None:
    """Reject transaction hash reuse across deals, amendments, and deadline extensions."""
    deal_conflict = (
        await db.execute(
            select(EscrowDeal.id).where(func.lower(EscrowDeal.fund_tx_hash) == clean_tx_hash)
        )
    ).scalar_one_or_none()
    if deal_conflict is not None:
        raise ConflictError(f"Transaction hash is already associated with escrow deal ({deal_conflict}).")

    amend_stmt = select(AgreementAmendment.id).where(
        func.lower(AgreementAmendment.registration_tx_hash) == clean_tx_hash
    )
    if exclude_amendment_id is not None:
        amend_stmt = amend_stmt.where(AgreementAmendment.id != exclude_amendment_id)
    amend_conflict = (await db.execute(amend_stmt)).scalar_one_or_none()
    if amend_conflict is not None:
        raise ConflictError(f"Transaction hash is already associated with agreement amendment ({amend_conflict}).")

    ext_stmt = select(DeadlineExtension.id).where(
        func.lower(DeadlineExtension.extension_tx_hash) == clean_tx_hash
    )
    if exclude_extension_id is not None:
        ext_stmt = ext_stmt.where(DeadlineExtension.id != exclude_extension_id)
    ext_conflict = (await db.execute(ext_stmt)).scalar_one_or_none()
    if ext_conflict is not None:
        raise ConflictError(f"Transaction hash is already associated with deadline extension ({ext_conflict}).")


def _verify_v3_tx_and_receipt(
    clean_tx_hash: str,
    expected_chain_id: int,
    expected_contract_addr: str,
) -> tuple[Any, Any, Any]:
    """
    Query the blockchain node directly for a mined V3 transaction and receipt,
    enforcing chain ID, contract destination, and receipt status == 1.
    Fails closed on any RPC failure, missing/pending receipt, or mismatch.
    """
    target_rpc: Optional[str] = None
    try:
        settings = get_settings()
        target_rpc = resolve_rpc_url_for_chain(int(expected_chain_id), settings)
        default_rpc = str(getattr(settings, "web3_rpc_url", "") or "").strip()
        w3 = get_web3() if target_rpc == default_rpc else get_web3(rpc_url=target_rpc)
    except Exception as exc:
        raise ValueError(f"Unable to initialize blockchain RPC client: {scrub_rpc_secrets(str(exc), target_rpc)}") from exc

    try:
        connected = bool(w3 and w3.is_connected())
    except Exception as exc:
        raise ValueError(f"Unable to connect to blockchain RPC node: {scrub_rpc_secrets(str(exc), target_rpc)}") from exc

    if not connected:
        raise ValueError("Unable to connect to blockchain RPC node.")

    try:
        current_chain_id = int(w3.eth.chain_id)
    except Exception as exc:
        raise ValueError(f"Failed to query chain ID from RPC: {scrub_rpc_secrets(str(exc), target_rpc)}") from exc

    if current_chain_id != int(expected_chain_id):
        raise ValueError(f"Chain ID mismatch. Expected {expected_chain_id}, got {current_chain_id}.")

    try:
        tx = w3.eth.get_transaction(clean_tx_hash)
    except Exception as exc:
        raise ValueError(f"Transaction not found on chain: {scrub_rpc_secrets(str(exc), target_rpc)}") from exc

    if tx is None or _extract_field(tx, "blockNumber") is None:
        raise ValueError("Transaction is missing or still pending (not mined yet).")

    tx_chain_id = _extract_field(tx, "chainId")
    if isinstance(tx_chain_id, int) and tx_chain_id != int(expected_chain_id):
        raise ValueError(f"Transaction chain ID mismatch. Expected {expected_chain_id}, got {tx_chain_id}.")

    tx_to = _extract_field(tx, "to")
    if not tx_to or not Web3.is_address(str(tx_to)):
        raise ValueError("Transaction destination address is missing or invalid.")
    if Web3.to_checksum_address(str(tx_to)) != Web3.to_checksum_address(expected_contract_addr):
        raise ValueError(
            f"Transaction destination ({tx_to}) does not match persisted V3 contract ({expected_contract_addr})."
        )

    try:
        receipt = w3.eth.get_transaction_receipt(clean_tx_hash)
    except Exception as exc:
        raise ValueError(f"Transaction receipt not found on chain: {scrub_rpc_secrets(str(exc), target_rpc)}") from exc

    if receipt is None or _extract_field(receipt, "blockNumber") is None:
        raise ValueError("Transaction receipt is missing or transaction is still pending.")

    receipt_status = _extract_field(receipt, "status")
    if receipt_status != 1:
        raise ValueError(f"Transaction failed on chain (status={receipt_status}).")

    receipt_to = _extract_field(receipt, "to")
    if receipt_to is not None:
        if not Web3.is_address(str(receipt_to)) or Web3.to_checksum_address(str(receipt_to)) != Web3.to_checksum_address(expected_contract_addr):
            raise ValueError(
                f"Receipt destination ({receipt_to}) does not match persisted V3 contract ({expected_contract_addr})."
            )

    contract = get_escrow_v3_contract(w3, expected_contract_addr, chain_id=expected_chain_id)
    if contract is None:
        raise ValueError("V3 escrow contract could not be loaded or ABI artifact is missing.")

    return tx, receipt, contract


def _decode_v3_tx_input(expected_contract_addr: str, tx: Any) -> tuple[str, dict[str, Any]]:
    """
    Decode V3 transaction calldata strictly using the compiled CipherTradeEscrowV3 ABI.
    Fails closed if calldata is missing, empty, or malformed.
    """
    raw_input = _extract_field(tx, "input")
    if raw_input is None:
        raw_input = _extract_field(tx, "data")
    if not raw_input or raw_input in ("0x", "0X", b""):
        raise ValueError("Transaction input calldata is missing or empty.")

    v3_abi = load_v3_contract_abi()
    if not v3_abi:
        raise ValueError("V3 contract ABI artifact is missing; cannot decode transaction input.")

    try:
        decoder = Web3().eth.contract(
            address=Web3.to_checksum_address(expected_contract_addr),
            abi=v3_abi,
        )
        fn_obj, fn_args = decoder.decode_function_input(raw_input)
        return fn_obj.fn_name, dict(fn_args)
    except Exception as exc:
        raise ValueError(f"Failed to decode V3 transaction input calldata: {exc}") from exc


async def _load_and_verify_deal_wallets(
    db: AsyncSession, deal: EscrowDeal, caller: User
) -> tuple[str, str, str]:
    """Load buyer and seller users, verify wallets and caller wallet ownership."""
    buyer = (await db.execute(select(User).where(User.id == deal.buyer_id))).scalar_one_or_none()
    seller = (await db.execute(select(User).where(User.id == deal.seller_id))).scalar_one_or_none()
    if buyer is None or seller is None:
        raise ValueError("Deal buyer or seller record not found.")

    if not buyer.wallet_address or not Web3.is_address(buyer.wallet_address):
        raise ValueError("Buyer does not have a verified wallet address.")
    if not seller.wallet_address or not Web3.is_address(seller.wallet_address):
        raise ValueError("Seller does not have a verified wallet address.")
    if not caller.wallet_address or not Web3.is_address(caller.wallet_address):
        raise ValueError("Caller does not have a verified wallet address.")

    buyer_wallet = Web3.to_checksum_address(buyer.wallet_address)
    seller_wallet = Web3.to_checksum_address(seller.wallet_address)
    caller_wallet = Web3.to_checksum_address(caller.wallet_address)

    if buyer_wallet == seller_wallet:
        raise ValueError("Self-deal with identical buyer and seller wallets is prohibited.")

    if caller.id == deal.buyer_id and caller_wallet != buyer_wallet:
        raise PermissionError("Caller wallet address does not match registered buyer wallet.")
    if caller.id == deal.seller_id and caller_wallet != seller_wallet:
        raise PermissionError("Caller wallet address does not match registered seller wallet.")

    return buyer_wallet, seller_wallet, caller_wallet


async def propose_or_create_amendment(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    token_address: Optional[str] = None,
    currency: Optional[str] = None,
    amount: Optional[str] = None,
    delivery_deadline: Optional[int] = None,
    *,
    token_decimals: Optional[int] = None,
    amount_base_units: Optional[str] = None,
) -> AgreementAmendment:
    """
    Propose a sequential agreement amendment (v2..vN) before funding.
    Preserves caller-owned transaction boundaries with savepoint isolation for concurrent proposals.
    Enforces strict token, currency, decimals, and party immutability.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Escrow deal not found.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied: only deal participants can propose amendments.")

    if deal.contract_version != "v3":
        raise ValueError("Agreement amendments are only supported for V3 escrow contracts.")

    # Pre-funding invariants
    if deal.on_chain_state is not None or deal.chain_deal_id is not None:
        raise ConflictError("Cannot amend agreement: deal has already been funded on-chain.")
    if deal.fund_tx_hash is not None:
        raise ConflictError("Cannot amend agreement: deal funding transaction is already recorded.")

    target_version = (deal.agreement_version or 1) + 1
    previous_hash = deal.agreement_hash
    if not previous_hash:
        raise ValueError("Deal missing authoritative agreement hash.")

    # L-1: Enforce immutable token, currency, and decimals configuration
    tok_addr = Web3.to_checksum_address(deal.token_address or ETH_SENTINEL_ADDRESS)
    tok_sym = (deal.token_symbol or "ETH").strip().upper()
    tok_decs = int(deal.token_decimals if deal.token_decimals is not None else 18)

    if currency is not None and currency.strip().upper() != tok_sym:
        raise ValueError(
            f"Token currency is immutable across agreement amendments: cannot change from '{tok_sym}' to '{currency}'."
        )
    if token_address is not None:
        if not Web3.is_address(token_address) or Web3.to_checksum_address(token_address) != tok_addr:
            raise ValueError(
                f"Token address is immutable across agreement amendments: cannot change from '{tok_addr}' to '{token_address}'."
            )
    if token_decimals is not None:
        if isinstance(token_decimals, bool) or not isinstance(token_decimals, int):
            raise ValueError("Token decimals must be a genuine integer.")
        if token_decimals < 0 or token_decimals > 255:
            raise ValueError(f"Token decimals must be within [0, 255], got {token_decimals}.")
        if token_decimals != tok_decs:
            raise ValueError(
                f"Token decimals are immutable across agreement amendments: cannot change from {tok_decs} to {token_decimals}."
            )

    # Exact integer base-unit amount conversion (zero float arithmetic for financial terms)
    if amount_base_units is not None:
        bu_str = validate_base_units_str(str(amount_base_units), field_name="amount_base_units")
        assert bu_str is not None
        if amount is not None:
            expected_from_disp = str(to_base_units(str(amount), decimals=tok_decs))
            if bu_str != expected_from_disp:
                raise ValueError(
                    f"Conflicting amendment amount ({amount} -> {expected_from_disp}) and amount_base_units ({bu_str})."
                )
        dec_eth = from_base_units(bu_str, decimals=tok_decs)
    elif amount is not None:
        bu_str = str(to_base_units(str(amount), decimals=tok_decs))
        dec_eth = from_base_units(bu_str, decimals=tok_decs)
    else:
        bu_str = validate_base_units_str(str(deal.amount_base_units), field_name="amount_base_units")
        assert bu_str is not None
        dec_eth = from_base_units(bu_str, decimals=tok_decs)

    if int(bu_str) <= 0:
        raise ValueError("Amendment amount must be strictly greater than zero.")

    # Determine delivery deadline (service-level boundary defense before hashing/persistence)
    if delivery_deadline is not None:
        new_dl = validate_unix_timestamp(delivery_deadline, field_name="Delivery deadline", allow_zero=False)
    else:
        new_dl = validate_unix_timestamp(int(deal.deadline_ts), field_name="Delivery deadline", allow_zero=False)
    if new_dl <= int(time.time()):
        raise ValueError("Delivery deadline must be in the future.")

    buyer_wallet, seller_wallet, _ = await _load_and_verify_deal_wallets(db, deal, user)

    if deal.fee_bps is None:
        raise ValueError("Deal is missing persisted fee_bps.")
    if not deal.treasury_address or not Web3.is_address(deal.treasury_address):
        raise ValueError("Deal is missing valid persisted treasury_address.")
    if deal.chain_id is None:
        raise ValueError("Deal is missing persisted chain_id.")
    if not deal.contract_address or not Web3.is_address(deal.contract_address):
        raise ValueError("Deal is missing valid persisted contract_address.")

    fee_bps = int(deal.fee_bps)
    treasury = Web3.to_checksum_address(deal.treasury_address)
    chain_id = int(deal.chain_id)
    contract_addr = Web3.to_checksum_address(deal.contract_address)

    # Compute new canonical agreement hash
    new_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal.id),
        agreement_version=target_version,
        previous_agreement_hash=previous_hash,
        offer_id=str(deal.offer_id),
        buyer_address=buyer_wallet,
        seller_address=seller_wallet,
        token_address=tok_addr,
        amount_base_units=int(bu_str),
        fee_bps=fee_bps,
        treasury_address=treasury,
        delivery_deadline=new_dl,
    )

    def _validate_existing_amendment_compat(existing_rec: AgreementAmendment) -> AgreementAmendment:
        if existing_rec.status in ("REJECTED", "SUPERSEDED"):
            raise ConflictError(f"Amendment version {target_version} is already in '{existing_rec.status}' state.")
        if (
            existing_rec.agreement_hash.lower() != new_hash.lower()
            or existing_rec.previous_agreement_hash.lower() != previous_hash.lower()
        ):
            raise ConflictError(
                f"Conflicting amendment already proposed for version {target_version} with different terms."
            )
        return existing_rec

    # Idempotent check before savepoint insertion
    existing = (
        await db.execute(
            select(AgreementAmendment).where(
                AgreementAmendment.deal_id == deal.id,
                AgreementAmendment.agreement_version == target_version,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return _validate_existing_amendment_compat(existing)

    amendment = AgreementAmendment(
        deal_id=deal.id,
        agreement_version=target_version,
        previous_agreement_hash=previous_hash,
        agreement_hash=new_hash,
        token_address=tok_addr,
        token_symbol=tok_sym,
        token_decimals=tok_decs,
        amount_base_units=bu_str,
        amount_eth=dec_eth,
        fee_bps=fee_bps,
        treasury_address=treasury,
        delivery_deadline=new_dl,
        chain_id=chain_id,
        contract_address=contract_addr,
        contract_version="v3",
        status="PROPOSED",
    )

    try:
        dialect_name = await _ensure_sqlite_outer_transaction(db)
        async with db.begin_nested():
            db.add(amendment)
            await db.flush()
        return amendment
    except IntegrityError as exc:
        conn = await db.connection()
        dialect_name = conn.dialect.name
        if not _is_amendment_version_uniqueness_collision(exc, dialect_name):
            raise

        # Savepoint rolled back cleanly; caller outer transaction and staged writes remain intact.
        winner = (
            await db.execute(
                select(AgreementAmendment).where(
                    AgreementAmendment.deal_id == deal.id,
                    AgreementAmendment.agreement_version == target_version,
                )
            )
        ).scalar_one_or_none()
        if winner is None:
            raise
        return _validate_existing_amendment_compat(winner)


async def create_amendment_consent_challenge(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    agreement_version: int,
) -> ConsentChallengeResponse:
    """
    Generate an EIP-712 challenge for a specific proposed agreement amendment.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.contract_version != "v3":
        raise ValueError("Agreement amendments are only supported for V3 escrow contracts.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.on_chain_state is not None or deal.fund_tx_hash is not None or deal.chain_deal_id is not None:
        raise ConflictError("Cannot amend agreement: deal is already funded.")

    amendment = (
        await db.execute(
            select(AgreementAmendment).where(
                AgreementAmendment.deal_id == deal.id,
                AgreementAmendment.agreement_version == agreement_version,
            )
        )
    ).scalar_one_or_none()
    if amendment is None:
        raise NotFoundError(f"Amendment version {agreement_version} not found.")

    if amendment.status in ("REGISTERED", "REJECTED", "SUPERSEDED"):
        raise ConflictError(f"Cannot challenge amendment in '{amendment.status}' state.")

    if amendment.agreement_version != (deal.agreement_version or 1) + 1:
        raise ConflictError(
            f"Amendment version {agreement_version} is not the next sequential version after {deal.agreement_version or 1}."
        )
    if not deal.agreement_hash or amendment.previous_agreement_hash.lower() != deal.agreement_hash.lower():
        raise ConflictError("Amendment previous agreement hash does not match current active deal hash.")

    buyer_wallet, seller_wallet, caller_wallet = await _load_and_verify_deal_wallets(db, deal, user)
    party_role = "buyer" if user.id == deal.buyer_id else "seller"

    nonce = secrets.token_hex(32)
    challenge_deadline = int(time.time()) + 600

    challenge = AgreementConsentChallenge(
        offer_id=deal.offer_id,
        deal_id=deal.id,
        user_id=user.id,
        party_role=party_role,
        wallet_address=caller_wallet,
        agreement_hash=amendment.agreement_hash,
        chain_id=amendment.chain_id,
        nonce=nonce,
        deadline=challenge_deadline,
    )
    db.add(challenge)
    await db.commit()

    message = {
        "agreementHash": amendment.agreement_hash.lower(),
        "previousAgreementHash": amendment.previous_agreement_hash.lower(),
        "agreementVersion": int(amendment.agreement_version),
        "offerId": str(deal.offer_id),
        "dealId": str(deal.id),
        "buyer": buyer_wallet,
        "seller": seller_wallet,
        "token": Web3.to_checksum_address(amendment.token_address),
        "amount": to_exact_uint256_str(amendment.amount_base_units, field_name="amount"),
        "feeBps": int(amendment.fee_bps),
        "treasury": Web3.to_checksum_address(amendment.treasury_address),
        "deliveryDeadline": int(amendment.delivery_deadline),
        "partyRole": party_role,
        "signer": caller_wallet,
        "nonce": nonce,
        "deadline": challenge_deadline,
    }

    return ConsentChallengeResponse(
        domain=get_consent_v3_eip712_domain(amendment.chain_id, amendment.contract_address),
        types=CONSENT_EIP712_TYPES_V3,
        primary_type="AgreementConsent",
        message=message,
        nonce=nonce,
        deadline=challenge_deadline,
    )


async def verify_and_record_amendment_consent(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    agreement_version: int,
    nonce: str,
    signature: str,
) -> ConsentVerifyResponse:
    """
    Verify and persist an EIP-712 consent signature for an agreement amendment.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.contract_version != "v3":
        raise ValueError("Agreement amendments are only supported for V3 escrow contracts.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.on_chain_state is not None or deal.fund_tx_hash is not None or deal.chain_deal_id is not None:
        raise ConflictError("Cannot consent to amendment: deal is already funded.")

    amendment = (
        await db.execute(
            select(AgreementAmendment).where(
                AgreementAmendment.deal_id == deal.id,
                AgreementAmendment.agreement_version == agreement_version,
            )
        )
    ).scalar_one_or_none()
    if amendment is None:
        raise NotFoundError("Amendment not found.")

    if amendment.status in ("REGISTERED", "REJECTED", "SUPERSEDED"):
        raise ConflictError(f"Amendment version {agreement_version} cannot accept consent in '{amendment.status}' state.")

    if amendment.agreement_version != (deal.agreement_version or 1) + 1:
        raise ConflictError("Amendment version is no longer the next sequential version.")
    if not deal.agreement_hash or amendment.previous_agreement_hash.lower() != deal.agreement_hash.lower():
        raise ConflictError("Amendment previous agreement hash no longer matches active deal hash.")

    buyer_wallet, seller_wallet, caller_wallet = await _load_and_verify_deal_wallets(db, deal, user)
    expected_role = "buyer" if user.id == deal.buyer_id else "seller"

    challenge = (
        await db.execute(
            select(AgreementConsentChallenge).where(
                AgreementConsentChallenge.nonce == nonce,
                AgreementConsentChallenge.deal_id == deal.id,
                AgreementConsentChallenge.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if challenge is None:
        raise ValueError("Invalid challenge nonce.")
    if challenge.used_at is not None:
        raise ConflictError("Challenge nonce has already been used.")
    if challenge.deadline < int(time.time()):
        raise ValueError("Challenge has expired.")
    if challenge.agreement_hash.lower() != amendment.agreement_hash.lower():
        raise ValueError("Challenge agreement hash does not match amendment.")
    if challenge.party_role != expected_role:
        raise PermissionError("Challenge party role does not match caller.")
    if Web3.to_checksum_address(challenge.wallet_address) != caller_wallet:
        raise PermissionError("Caller wallet address changed since challenge creation.")
    if challenge.chain_id != amendment.chain_id:
        raise ValueError("Challenge chain ID does not match amendment chain ID.")

    # Verify cryptographic signature
    valid = verify_consent_signature_v3(
        agreement_hash=amendment.agreement_hash,
        previous_agreement_hash=amendment.previous_agreement_hash,
        agreement_version=amendment.agreement_version,
        offer_id=str(deal.offer_id),
        deal_id=str(deal.id),
        buyer_address=buyer_wallet,
        seller_address=seller_wallet,
        token_address=amendment.token_address,
        amount_base_units=int(amendment.amount_base_units),
        fee_bps=amendment.fee_bps,
        treasury_address=amendment.treasury_address,
        delivery_deadline=amendment.delivery_deadline,
        party_role=challenge.party_role,
        signer_address=caller_wallet,
        nonce=challenge.nonce,
        deadline=challenge.deadline,
        signature=signature,
        chain_id=amendment.chain_id,
        contract_address=amendment.contract_address,
    )
    if not valid:
        raise ValueError("Invalid cryptographic signature for amendment consent.")

    # Atomically consume challenge nonce
    now_ts = _now()
    consume_res = await db.execute(
        update(AgreementConsentChallenge)
        .where(
            AgreementConsentChallenge.id == challenge.id,
            AgreementConsentChallenge.used_at.is_(None),
        )
        .values(used_at=now_ts)
        .execution_options(synchronize_session=False)
    )
    if consume_res.rowcount != 1:
        await db.rollback()
        raise ConflictError("Challenge nonce has already been used.")
    challenge.used_at = now_ts

    consent = AgreementConsent(
        offer_id=deal.offer_id,
        deal_id=deal.id,
        user_id=user.id,
        party_role=challenge.party_role,
        signer_wallet=caller_wallet,
        agreement_hash=amendment.agreement_hash,
        chain_id=amendment.chain_id,
        nonce=challenge.nonce,
        signature=signature,
        deadline=challenge.deadline,
        agreement_version=amendment.agreement_version,
        token_address=amendment.token_address,
        amount_base_units=amendment.amount_base_units,
        fee_bps=amendment.fee_bps,
        treasury_address=amendment.treasury_address,
        previous_agreement_hash=amendment.previous_agreement_hash,
    )
    db.add(consent)

    # Check if both consented
    buyer_consent = (
        await db.execute(
            select(AgreementConsent).where(
                AgreementConsent.deal_id == deal.id,
                AgreementConsent.agreement_version == amendment.agreement_version,
                AgreementConsent.party_role == "buyer",
            )
        )
    ).scalar_one_or_none()
    seller_consent = (
        await db.execute(
            select(AgreementConsent).where(
                AgreementConsent.deal_id == deal.id,
                AgreementConsent.agreement_version == amendment.agreement_version,
                AgreementConsent.party_role == "seller",
            )
        )
    ).scalar_one_or_none()

    both = (buyer_consent is not None or challenge.party_role == "buyer") and (
        seller_consent is not None or challenge.party_role == "seller"
    )
    if both:
        amendment.status = "CONSENTED"

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Consent for this party and amendment version has already been recorded.") from exc

    return ConsentVerifyResponse(
        status="success",
        verified=True,
        offer_id=deal.offer_id,
        deal_id=deal.id,
        party_role=challenge.party_role,
        signer_wallet=caller_wallet,
        agreement_hash=amendment.agreement_hash,
        both_consented=both,
        can_fund=False,  # Amendments must be registered on-chain before Path B funding
    )


async def _validate_amendment_bilateral_consents(
    db: AsyncSession,
    deal: EscrowDeal,
    amendment: AgreementAmendment,
    buyer_wallet: str,
    seller_wallet: str,
) -> tuple[AgreementConsent, AgreementConsent]:
    """
    Retrieve and cryptographically validate both buyer and seller consents
    and their underlying non-superseded challenges for an agreement amendment.
    """
    buyer_consent = (
        await db.execute(
            select(AgreementConsent).where(
                AgreementConsent.deal_id == deal.id,
                AgreementConsent.offer_id == deal.offer_id,
                AgreementConsent.agreement_version == amendment.agreement_version,
                AgreementConsent.party_role == "buyer",
            )
        )
    ).scalar_one_or_none()
    seller_consent = (
        await db.execute(
            select(AgreementConsent).where(
                AgreementConsent.deal_id == deal.id,
                AgreementConsent.offer_id == deal.offer_id,
                AgreementConsent.agreement_version == amendment.agreement_version,
                AgreementConsent.party_role == "seller",
            )
        )
    ).scalar_one_or_none()

    if not buyer_consent or not seller_consent:
        raise ConflictError("Both buyer and seller must consent before registration can proceed.")

    for role_label, consent, expected_uid, expected_wallet in (
        ("buyer", buyer_consent, deal.buyer_id, buyer_wallet),
        ("seller", seller_consent, deal.seller_id, seller_wallet),
    ):
        if consent.user_id != expected_uid:
            raise ValueError(f"{role_label.capitalize()} consent user ID does not match deal {role_label}.")
        if Web3.to_checksum_address(consent.signer_wallet) != expected_wallet:
            raise ValueError(f"{role_label.capitalize()} consent signer wallet does not match deal {role_label}.")
        if consent.agreement_hash.lower() != amendment.agreement_hash.lower():
            raise ValueError(f"{role_label.capitalize()} consent agreement hash does not match amendment.")
        if (consent.previous_agreement_hash or "").lower() != amendment.previous_agreement_hash.lower():
            raise ValueError(f"{role_label.capitalize()} consent previous agreement hash mismatch.")
        if consent.chain_id != amendment.chain_id:
            raise ValueError(f"{role_label.capitalize()} consent chain ID mismatch.")

        ch = (
            await db.execute(
                select(AgreementConsentChallenge).where(
                    AgreementConsentChallenge.nonce == consent.nonce,
                    AgreementConsentChallenge.deal_id == deal.id,
                    AgreementConsentChallenge.user_id == expected_uid,
                    AgreementConsentChallenge.party_role == role_label,
                )
            )
        ).scalar_one_or_none()
        if ch is None or ch.used_at is None:
            raise ValueError(f"Authoritative completed challenge for {role_label} consent not found.")
        if ch.agreement_hash.lower() != amendment.agreement_hash.lower():
            raise ValueError(f"{role_label.capitalize()} challenge hash does not match amendment.")

        newer_ch = (
            await db.execute(
                select(AgreementConsentChallenge.id).where(
                    AgreementConsentChallenge.deal_id == deal.id,
                    AgreementConsentChallenge.user_id == expected_uid,
                    AgreementConsentChallenge.agreement_hash == amendment.agreement_hash,
                    AgreementConsentChallenge.created_at > ch.created_at,
                )
            )
        ).scalars().first()
        if newer_ch is not None:
            raise ConflictError(f"{role_label.capitalize()} amendment consent was superseded by a newer challenge.")

        sig_ok = verify_consent_signature_v3(
            agreement_hash=amendment.agreement_hash,
            previous_agreement_hash=amendment.previous_agreement_hash,
            agreement_version=amendment.agreement_version,
            offer_id=str(deal.offer_id),
            deal_id=str(deal.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=amendment.token_address,
            amount_base_units=int(amendment.amount_base_units),
            fee_bps=amendment.fee_bps,
            treasury_address=amendment.treasury_address,
            delivery_deadline=amendment.delivery_deadline,
            party_role=role_label,
            signer_address=expected_wallet,
            nonce=consent.nonce,
            deadline=consent.deadline,
            signature=consent.signature,
            chain_id=amendment.chain_id,
            contract_address=amendment.contract_address,
        )
        if not sig_ok:
            raise ValueError(f"{role_label.capitalize()} amendment consent signature failed EIP-712 verification.")

    return buyer_consent, seller_consent


async def get_amendment_registration_payload(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    agreement_version: int,
) -> ContractRegistrationPayloadResponse:
    """
    Retrieve authoritative payload for registerAgreementAmendment.
    Rejects unauthorized, unfunded-mismatch, unconsented, or superseded amendments.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.contract_version != "v3":
        raise ValueError("Agreement amendments are only supported for V3 escrow contracts.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.on_chain_state is not None or deal.fund_tx_hash is not None or deal.chain_deal_id is not None:
        raise ConflictError("Cannot generate amendment registration payload: deal is already funded.")

    amendment = (
        await db.execute(
            select(AgreementAmendment).where(
                AgreementAmendment.deal_id == deal.id,
                AgreementAmendment.agreement_version == agreement_version,
            )
        )
    ).scalar_one_or_none()
    if amendment is None:
        raise NotFoundError("Amendment not found.")

    if amendment.status in ("REGISTERED", "REJECTED", "SUPERSEDED"):
        raise ConflictError(
            f"Amendment version {agreement_version} cannot generate registration payload in status '{amendment.status}'."
        )
    if amendment.agreement_version != (deal.agreement_version or 1) + 1:
        raise ConflictError("Amendment version is not the next sequential version.")
    if not deal.agreement_hash or amendment.previous_agreement_hash.lower() != deal.agreement_hash.lower():
        raise ConflictError("Amendment previous agreement hash does not match current active deal hash.")

    buyer_wallet, seller_wallet, _ = await _load_and_verify_deal_wallets(db, deal, user)
    buyer_consent, seller_consent = await _validate_amendment_bilateral_consents(
        db, deal, amendment, buyer_wallet, seller_wallet
    )
    if amendment.status != "CONSENTED":
        raise ConflictError(
            f"Amendment version {agreement_version} cannot generate registration payload in status '{amendment.status}'."
        )

    agreement_payload = CommercialAgreementV3Payload(
        agreementHash=amendment.agreement_hash,
        previousAgreementHash=amendment.previous_agreement_hash,
        agreementVersion=amendment.agreement_version,
        offerId=str(deal.offer_id),
        dealId=str(deal.id),
        buyer=buyer_wallet,
        seller=seller_wallet,
        token=Web3.to_checksum_address(amendment.token_address),
        amount=amendment.amount_base_units,
        feeBps=amendment.fee_bps,
        treasury=Web3.to_checksum_address(amendment.treasury_address),
        deliveryDeadline=amendment.delivery_deadline,
    )

    buyer_proof = PartyConsentProofPayload(
        nonce=buyer_consent.nonce,
        deadline=buyer_consent.deadline,
        signature=buyer_consent.signature,
    )
    seller_proof = PartyConsentProofPayload(
        nonce=seller_consent.nonce,
        deadline=seller_consent.deadline,
        signature=seller_consent.signature,
    )

    return ContractRegistrationPayloadResponse(
        deal_id=deal.id,
        agreement=agreement_payload,
        buyerConsent=buyer_proof,
        sellerConsent=seller_proof,
        contract_address=Web3.to_checksum_address(amendment.contract_address),
        chain_id=amendment.chain_id,
    )


async def confirm_amendment_registered(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    agreement_version: int,
    tx_hash: Optional[str],
) -> AgreementAmendment:
    """
    Confirm on-chain registration of a bilaterally consented sequential agreement amendment.
    Enforces strict pre-funding state, sequential version ordering, bilateral EIP-712 consents,
    and full Web3 transaction, calldata, AgreementAmended event, and getAuthorizedAgreement verification.
    """
    clean_tx_hash = _validate_tx_hash(tx_hash)

    conn = await db.connection()
    use_for_update = conn.dialect.name != "sqlite"

    deal_stmt = select(EscrowDeal).where(EscrowDeal.id == deal_id)
    if use_for_update:
        deal_stmt = deal_stmt.with_for_update()
    deal = (await db.execute(deal_stmt)).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.contract_version != "v3":
        raise ValueError("Agreement amendments are only supported for V3 escrow contracts.")

    if deal.chain_id is None:
        raise ValueError("Deal is missing persisted chain_id.")
    if not deal.contract_address or not Web3.is_address(deal.contract_address):
        raise ValueError("Deal is missing valid persisted contract_address.")
    persisted_chain_id = int(deal.chain_id)
    persisted_contract_addr = Web3.to_checksum_address(deal.contract_address)

    buyer_wallet, seller_wallet, _ = await _load_and_verify_deal_wallets(db, deal, user)

    # Pre-funding guard: no confirmation allowed after funding
    if deal.on_chain_state is not None or deal.fund_tx_hash is not None or deal.chain_deal_id is not None:
        raise ConflictError("Cannot confirm amendment: deal has already been funded on-chain.")

    amend_stmt = select(AgreementAmendment).where(
        AgreementAmendment.deal_id == deal.id,
        AgreementAmendment.agreement_version == agreement_version,
    )
    if use_for_update:
        amend_stmt = amend_stmt.with_for_update()
    amendment = (await db.execute(amend_stmt)).scalar_one_or_none()
    if amendment is None:
        raise NotFoundError("Amendment not found.")

    current_version = int(deal.agreement_version or 1)

    # Idempotency & version reversion guard
    if amendment.status == "REGISTERED":
        if amendment.agreement_version != current_version:
            raise ConflictError(
                f"Cannot re-confirm superseded amendment version {amendment.agreement_version}; "
                f"active deal version is {current_version}."
            )
        if (amendment.registration_tx_hash or "").lower() != clean_tx_hash:
            raise ConflictError(
                f"Amendment version {amendment.agreement_version} is already registered with a different transaction hash."
            )
        return amendment

    if amendment.status != "CONSENTED":
        raise ConflictError(
            f"Amendment version {agreement_version} cannot be registered in status '{amendment.status}'. "
            "Both buyer and seller must consent before confirmation."
        )

    # M-1: Enforce strict sequential version ordering & previous-hash chaining
    if amendment.agreement_version <= current_version:
        raise ConflictError(
            f"Cannot confirm older or superseded amendment version {amendment.agreement_version}; "
            f"active deal version is {current_version}."
        )
    if amendment.agreement_version != current_version + 1:
        raise ConflictError(
            f"Sequential amendment version mismatch: expected version {current_version + 1}, "
            f"got {amendment.agreement_version}."
        )
    if not deal.agreement_hash or amendment.previous_agreement_hash.lower() != deal.agreement_hash.lower():
        raise ConflictError("Amendment previous_agreement_hash does not match active deal agreement hash.")

    # Verify amendment metadata matches persisted deal invariants
    if amendment.chain_id != persisted_chain_id:
        raise ValueError(f"Amendment chain_id ({amendment.chain_id}) does not match deal chain_id ({persisted_chain_id}).")
    if Web3.to_checksum_address(amendment.contract_address) != persisted_contract_addr:
        raise ValueError("Amendment contract_address does not match deal contract_address.")

    expected_token = Web3.to_checksum_address(deal.token_address or ETH_SENTINEL_ADDRESS)
    if Web3.to_checksum_address(amendment.token_address) != expected_token:
        raise ValueError("Amendment token address violates token immutability invariant.")
    if amendment.token_symbol != deal.token_symbol or amendment.token_decimals != deal.token_decimals:
        raise ValueError("Amendment token metadata violates token immutability invariant.")
    if deal.fee_bps is not None and int(amendment.fee_bps) != int(deal.fee_bps):
        raise ValueError("Amendment fee_bps does not match deal fee_bps.")
    if deal.treasury_address and Web3.to_checksum_address(amendment.treasury_address) != Web3.to_checksum_address(deal.treasury_address):
        raise ValueError("Amendment treasury address does not match deal treasury.")

    recomputed_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal.id),
        agreement_version=amendment.agreement_version,
        previous_agreement_hash=amendment.previous_agreement_hash,
        offer_id=str(deal.offer_id),
        buyer_address=buyer_wallet,
        seller_address=seller_wallet,
        token_address=expected_token,
        amount_base_units=int(amendment.amount_base_units),
        fee_bps=int(amendment.fee_bps),
        treasury_address=Web3.to_checksum_address(amendment.treasury_address),
        delivery_deadline=int(amendment.delivery_deadline),
    )
    if recomputed_hash.lower() != amendment.agreement_hash.lower():
        raise ValueError("Amendment agreement hash does not match canonical terms hash.")

    # Transaction replay protection across deals, amendments, and extensions
    await _ensure_tx_hash_unused(db, clean_tx_hash, exclude_amendment_id=amendment.id)

    # Bilateral EIP-712 consent & challenge validation
    buyer_consent, seller_consent = await _validate_amendment_bilateral_consents(
        db, deal, amendment, buyer_wallet, seller_wallet
    )

    # On-chain RPC verification (fails closed on unavailable RPC, pending/failed tx, or mismatch)
    tx, receipt, contract = _verify_v3_tx_and_receipt(
        clean_tx_hash=clean_tx_hash,
        expected_chain_id=persisted_chain_id,
        expected_contract_addr=persisted_contract_addr,
    )

    # Decode and verify registerAgreementAmendment calldata
    fn_name, fn_args = _decode_v3_tx_input(persisted_contract_addr, tx)
    if fn_name != "registerAgreementAmendment":
        raise ValueError(f"Expected 'registerAgreementAmendment' call, got '{fn_name}'.")

    call_ag = _extract_field(fn_args, "newAgreement")
    if not call_ag:
        raise ValueError("Decoded transaction missing 'newAgreement' parameter.")
    if _bytes32_to_hex(_extract_field(call_ag, "agreementHash")) != amendment.agreement_hash.lower():
        raise ValueError("Transaction newAgreement.agreementHash does not match amendment.")
    if _bytes32_to_hex(_extract_field(call_ag, "previousAgreementHash")) != amendment.previous_agreement_hash.lower():
        raise ValueError("Transaction newAgreement.previousAgreementHash does not match amendment.")
    if int(_extract_field(call_ag, "agreementVersion")) != int(amendment.agreement_version):
        raise ValueError("Transaction newAgreement.agreementVersion does not match amendment.")
    if str(_extract_field(call_ag, "offerId")) != str(deal.offer_id):
        raise ValueError("Transaction newAgreement.offerId does not match deal offer ID.")
    if str(_extract_field(call_ag, "dealId")) != str(deal.id):
        raise ValueError("Transaction newAgreement.dealId does not match deal ID.")
    if Web3.to_checksum_address(_extract_field(call_ag, "buyer")) != buyer_wallet:
        raise ValueError("Transaction newAgreement.buyer does not match deal buyer.")
    if Web3.to_checksum_address(_extract_field(call_ag, "seller")) != seller_wallet:
        raise ValueError("Transaction newAgreement.seller does not match deal seller.")
    if Web3.to_checksum_address(_extract_field(call_ag, "token")) != expected_token:
        raise ValueError("Transaction newAgreement.token does not match deal token.")
    if int(_extract_field(call_ag, "amount")) != int(amendment.amount_base_units):
        raise ValueError("Transaction newAgreement.amount does not match amendment.")
    if int(_extract_field(call_ag, "feeBps")) != int(amendment.fee_bps):
        raise ValueError("Transaction newAgreement.feeBps does not match amendment.")
    if Web3.to_checksum_address(_extract_field(call_ag, "treasury")) != Web3.to_checksum_address(amendment.treasury_address):
        raise ValueError("Transaction newAgreement.treasury does not match amendment.")
    if int(_extract_field(call_ag, "deliveryDeadline")) != int(amendment.delivery_deadline):
        raise ValueError("Transaction newAgreement.deliveryDeadline does not match amendment.")

    call_bp = _extract_field(fn_args, "buyerProof")
    call_sp = _extract_field(fn_args, "sellerProof")
    if (
        not call_bp
        or str(_extract_field(call_bp, "nonce")) != buyer_consent.nonce
        or int(_extract_field(call_bp, "deadline")) != int(buyer_consent.deadline)
    ):
        raise ValueError("Transaction buyerProof does not match persisted buyer consent.")
    if (
        not call_sp
        or str(_extract_field(call_sp, "nonce")) != seller_consent.nonce
        or int(_extract_field(call_sp, "deadline")) != int(seller_consent.deadline)
    ):
        raise ValueError("Transaction sellerProof does not match persisted seller consent.")

    # Verify emitted AgreementAmended event
    expected_uuid_hash = agreement_service.compute_deal_uuid_hash(deal.id).lower()
    try:
        events = contract.events.AgreementAmended().process_receipt(receipt)
    except Exception as exc:
        raise ValueError(
            f"Failed to decode AgreementAmended event from receipt: {scrub_rpc_secrets(str(exc))}"
        ) from exc

    if not events:
        raise ValueError("No AgreementAmended event emitted in transaction.")

    matched_event = None
    for ev in events:
        ev_addr = _extract_field(ev, "address")
        if not ev_addr or Web3.to_checksum_address(str(ev_addr)) != persisted_contract_addr:
            continue
        ev_args = _extract_field(ev, "args") or {}
        if (
            _bytes32_to_hex(_extract_field(ev_args, "dealUuidHash")) == expected_uuid_hash
            and int(_extract_field(ev_args, "version")) == int(amendment.agreement_version)
            and _bytes32_to_hex(_extract_field(ev_args, "agreementHash")) == amendment.agreement_hash.lower()
            and _bytes32_to_hex(_extract_field(ev_args, "previousAgreementHash")) == amendment.previous_agreement_hash.lower()
            and Web3.to_checksum_address(_extract_field(ev_args, "token")) == expected_token
            and int(_extract_field(ev_args, "amount")) == int(amendment.amount_base_units)
            and int(_extract_field(ev_args, "deliveryDeadline")) == int(amendment.delivery_deadline)
        ):
            matched_event = ev
            break

    if matched_event is None:
        raise ValueError("AgreementAmended event parameters do not match the expected amendment and deal.")

    # Cross-check on-chain getter getAuthorizedAgreement(dealUuidHash)
    uuid_hash_bytes = Web3.keccak(text=str(deal.id))
    try:
        auth_ag = contract.functions.getAuthorizedAgreement(uuid_hash_bytes).call()
    except Exception as exc:
        raise ValueError(
            f"Failed to read getAuthorizedAgreement() from V3 contract: {scrub_rpc_secrets(str(exc))}"
        ) from exc

    if not isinstance(auth_ag, (tuple, list)) or len(auth_ag) != 11:
        raise ValueError("Unexpected response format from contract getAuthorizedAgreement().")

    (
        oc_ver,
        oc_ag_hash,
        oc_prev_hash,
        oc_offer_id,
        oc_buyer,
        oc_seller,
        oc_token,
        oc_amount,
        oc_fee_bps,
        oc_treasury,
        oc_deadline,
    ) = auth_ag

    if int(oc_ver) != int(amendment.agreement_version):
        raise ValueError(f"On-chain authorized version ({oc_ver}) does not match amendment ({amendment.agreement_version}).")
    if _bytes32_to_hex(oc_ag_hash) != amendment.agreement_hash.lower():
        raise ValueError("On-chain authorized agreementHash does not match amendment.")
    if _bytes32_to_hex(oc_prev_hash) != amendment.previous_agreement_hash.lower():
        raise ValueError("On-chain authorized previousAgreementHash does not match amendment.")
    if str(oc_offer_id) != str(deal.offer_id):
        raise ValueError("On-chain authorized offerId does not match deal offer ID.")
    if Web3.to_checksum_address(oc_buyer) != buyer_wallet:
        raise ValueError("On-chain authorized buyer does not match deal buyer.")
    if Web3.to_checksum_address(oc_seller) != seller_wallet:
        raise ValueError("On-chain authorized seller does not match deal seller.")
    if Web3.to_checksum_address(oc_token) != expected_token:
        raise ValueError("On-chain authorized token does not match deal token.")
    if int(oc_amount) != int(amendment.amount_base_units):
        raise ValueError("On-chain authorized amount does not match amendment.")
    if int(oc_fee_bps) != int(amendment.fee_bps):
        raise ValueError("On-chain authorized feeBps does not match amendment.")
    if Web3.to_checksum_address(oc_treasury) != Web3.to_checksum_address(amendment.treasury_address):
        raise ValueError("On-chain authorized treasury does not match amendment.")
    if int(oc_deadline) != int(amendment.delivery_deadline):
        raise ValueError("On-chain authorized deliveryDeadline does not match amendment.")

    # Atomic conditional state transitions
    now_ts = _now()
    try:
        res_amend = await db.execute(
            update(AgreementAmendment)
            .where(
                AgreementAmendment.id == amendment.id,
                AgreementAmendment.status == "CONSENTED",
            )
            .values(
                status="REGISTERED",
                registration_tx_hash=clean_tx_hash,
                registered_at=now_ts,
                updated_at=now_ts,
            )
            .execution_options(synchronize_session=False)
        )
        if res_amend.rowcount != 1:
            await db.rollback()
            raise ConflictError("Concurrent state transition detected on amendment record.")

        res_deal = await db.execute(
            update(EscrowDeal)
            .where(
                EscrowDeal.id == deal.id,
                EscrowDeal.agreement_version == current_version,
                EscrowDeal.on_chain_state.is_(None),
                EscrowDeal.fund_tx_hash.is_(None),
                EscrowDeal.chain_deal_id.is_(None),
            )
            .values(
                agreement_version=amendment.agreement_version,
                previous_agreement_hash=amendment.previous_agreement_hash,
                agreement_hash=amendment.agreement_hash,
                token_address=expected_token,
                token_symbol=deal.token_symbol,
                token_decimals=deal.token_decimals,
                amount_base_units=amendment.amount_base_units,
                amount_eth=amendment.amount_eth,
                fee_bps=amendment.fee_bps,
                treasury_address=amendment.treasury_address,
                deadline_ts=amendment.delivery_deadline,
                updated_at=now_ts,
            )
            .execution_options(synchronize_session=False)
        )
        if res_deal.rowcount != 1:
            await db.rollback()
            raise ConflictError("Concurrent state modification detected on escrow deal during amendment confirmation.")

        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Database integrity conflict: registration transaction hash or amendment state conflict."
        ) from exc
    except SQLAlchemyError:
        await db.rollback()
        raise

    await db.refresh(amendment)
    await db.refresh(deal)
    return amendment


# ─── Post-Funding Deadline Extension Implementation ──────────────────────────

async def create_deadline_extension_challenge(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    new_deadline: int,
) -> DeadlineExtensionChallengeResponse:
    """
    Generate an EIP-712 challenge for a post-funding delivery deadline extension.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    # Invariants: must be FUNDED V3 deal
    if deal.contract_version != "v3":
        raise ValueError("Deadline extension via this method is only supported for V3 escrow contracts.")
    if deal.chain_deal_id is None:
        raise ConflictError("Deal is not linked to an on-chain deal ID.")
    if deal.on_chain_state != EscrowState.FUNDED:
        raise ConflictError(f"Deadline extension permitted only in FUNDED state; current: {deal.on_chain_state}")
    if not deal.agreement_hash:
        raise ValueError("Deal is missing persisted funding agreement hash.")
    if deal.chain_id is None:
        raise ValueError("Deal is missing persisted chain_id.")
    if not deal.contract_address or not Web3.is_address(deal.contract_address):
        raise ValueError("Deal is missing valid persisted contract_address.")

    new_deadline = validate_unix_timestamp(new_deadline, field_name="New deadline", allow_zero=False)
    if int(new_deadline) <= int(deal.deadline_ts):
        raise ValueError(f"New deadline ({new_deadline}) must be strictly later than current deadline ({deal.deadline_ts}).")

    buyer_wallet, seller_wallet, caller_wallet = await _load_and_verify_deal_wallets(db, deal, user)
    party_role = "buyer" if user.id == deal.buyer_id else "seller"

    deal_uuid_hash = agreement_service.compute_deal_uuid_hash(deal.id)
    contract_addr = Web3.to_checksum_address(deal.contract_address)
    chain_id = int(deal.chain_id)

    nonce = secrets.token_hex(32)
    challenge_deadline = int(time.time()) + 600

    challenge = DeadlineExtensionChallenge(
        deal_id=deal.id,
        user_id=user.id,
        party_role=party_role,
        wallet_address=caller_wallet,
        chain_deal_id=deal.chain_deal_id,
        deal_uuid_hash=deal_uuid_hash,
        agreement_hash=deal.agreement_hash,
        current_deadline=deal.deadline_ts,
        new_deadline=int(new_deadline),
        chain_id=chain_id,
        contract_address=contract_addr,
        nonce=nonce,
        deadline=challenge_deadline,
    )
    db.add(challenge)
    await db.commit()

    message = {
        "chainDealId": int(deal.chain_deal_id),
        "dealUuidHash": deal_uuid_hash.lower(),
        "agreementHash": deal.agreement_hash.lower(),
        "buyer": buyer_wallet,
        "seller": seller_wallet,
        "currentDeadline": int(deal.deadline_ts),
        "newDeadline": int(new_deadline),
        "partyRole": party_role,
        "signer": caller_wallet,
        "nonce": nonce,
        "deadline": challenge_deadline,
    }

    return DeadlineExtensionChallengeResponse(
        domain=get_deadline_extension_eip712_domain(chain_id, contract_addr),
        types=DEADLINE_EXTENSION_EIP712_TYPES,
        primary_type="DeadlineExtension",
        message=message,
        nonce=nonce,
        deadline=challenge_deadline,
    )


async def verify_and_record_extension_consent(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    nonce: str,
    signature: str,
) -> ConsentVerifyResponse:
    """
    Verify and persist an EIP-712 consent signature for a deadline extension.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.contract_version != "v3":
        raise ValueError("Deadline extension is only supported for V3 escrow contracts.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.on_chain_state != EscrowState.FUNDED:
        raise ConflictError("Deadline extension permitted only on FUNDED deals.")

    buyer_wallet, seller_wallet, caller_wallet = await _load_and_verify_deal_wallets(db, deal, user)
    expected_role = "buyer" if user.id == deal.buyer_id else "seller"

    challenge = (
        await db.execute(
            select(DeadlineExtensionChallenge).where(
                DeadlineExtensionChallenge.nonce == nonce,
                DeadlineExtensionChallenge.deal_id == deal.id,
                DeadlineExtensionChallenge.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if challenge is None:
        raise ValueError("Invalid challenge nonce.")
    if challenge.used_at is not None:
        raise ConflictError("Challenge nonce has already been used.")
    if challenge.deadline < int(time.time()):
        raise ValueError("Challenge has expired.")
    if challenge.party_role != expected_role:
        raise PermissionError("Challenge party role does not match caller.")
    if Web3.to_checksum_address(challenge.wallet_address) != caller_wallet:
        raise PermissionError("Caller wallet address changed since challenge creation.")

    # Guard against stale concurrent changes
    if challenge.current_deadline != deal.deadline_ts:
        raise ConflictError("Deal deadline changed after challenge was issued. Please request fresh challenge.")
    if not deal.agreement_hash or challenge.agreement_hash.lower() != deal.agreement_hash.lower():
        raise ConflictError("Challenge agreement hash does not match deal agreement hash.")
    if challenge.chain_deal_id != deal.chain_deal_id:
        raise ConflictError("Challenge chain_deal_id does not match deal.")
    if deal.chain_id is not None and challenge.chain_id != int(deal.chain_id):
        raise ConflictError("Challenge chain ID does not match deal chain ID.")
    if deal.contract_address and Web3.to_checksum_address(challenge.contract_address) != Web3.to_checksum_address(deal.contract_address):
        raise ConflictError("Challenge contract address does not match deal contract address.")

    valid = verify_deadline_extension_signature(
        chain_deal_id=challenge.chain_deal_id,
        deal_uuid_hash=challenge.deal_uuid_hash,
        agreement_hash=challenge.agreement_hash,
        buyer_address=buyer_wallet,
        seller_address=seller_wallet,
        current_deadline=challenge.current_deadline,
        new_deadline=challenge.new_deadline,
        party_role=challenge.party_role,
        signer_address=caller_wallet,
        nonce=challenge.nonce,
        deadline=challenge.deadline,
        signature=signature,
        chain_id=challenge.chain_id,
        contract_address=challenge.contract_address,
    )
    if not valid:
        raise ValueError("Invalid cryptographic signature for deadline extension.")

    now_ts = _now()
    consume_res = await db.execute(
        update(DeadlineExtensionChallenge)
        .where(
            DeadlineExtensionChallenge.id == challenge.id,
            DeadlineExtensionChallenge.used_at.is_(None),
        )
        .values(used_at=now_ts)
        .execution_options(synchronize_session=False)
    )
    if consume_res.rowcount != 1:
        await db.rollback()
        raise ConflictError("Challenge nonce has already been used.")
    challenge.used_at = now_ts

    consent = DeadlineExtensionConsent(
        deal_id=deal.id,
        user_id=user.id,
        party_role=challenge.party_role,
        signer_wallet=caller_wallet,
        chain_deal_id=challenge.chain_deal_id,
        deal_uuid_hash=challenge.deal_uuid_hash,
        agreement_hash=challenge.agreement_hash,
        current_deadline=challenge.current_deadline,
        new_deadline=challenge.new_deadline,
        chain_id=challenge.chain_id,
        contract_address=challenge.contract_address,
        nonce=challenge.nonce,
        signature=signature,
        deadline=challenge.deadline,
    )
    db.add(consent)

    buyer_consent = (
        await db.execute(
            select(DeadlineExtensionConsent).where(
                DeadlineExtensionConsent.deal_id == deal.id,
                DeadlineExtensionConsent.new_deadline == challenge.new_deadline,
                DeadlineExtensionConsent.party_role == "buyer",
            )
        )
    ).scalar_one_or_none()
    seller_consent = (
        await db.execute(
            select(DeadlineExtensionConsent).where(
                DeadlineExtensionConsent.deal_id == deal.id,
                DeadlineExtensionConsent.new_deadline == challenge.new_deadline,
                DeadlineExtensionConsent.party_role == "seller",
            )
        )
    ).scalar_one_or_none()

    both = (buyer_consent is not None or challenge.party_role == "buyer") and (
        seller_consent is not None or challenge.party_role == "seller"
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Deadline extension consent for this party and deadline has already been recorded.") from exc

    return ConsentVerifyResponse(
        status="success",
        verified=True,
        offer_id=deal.offer_id,
        deal_id=deal.id,
        party_role=challenge.party_role,
        signer_wallet=caller_wallet,
        agreement_hash=challenge.agreement_hash,
        both_consented=both,
        can_fund=False,
    )


async def _validate_extension_bilateral_consents(
    db: AsyncSession,
    deal: EscrowDeal,
    new_deadline: int,
    expected_current_deadline: int,
    buyer_wallet: str,
    seller_wallet: str,
    persisted_chain_id: int,
    persisted_contract_addr: str,
) -> tuple[DeadlineExtensionConsent, DeadlineExtensionConsent]:
    """
    Retrieve and cryptographically validate both buyer and seller deadline extension consents,
    confirming both bind to the exact same deal, challenge parameters, current deadline, new deadline,
    agreement hash, chain ID, and contract address, and were not superseded by newer challenges.
    """
    buyer_consent = (
        await db.execute(
            select(DeadlineExtensionConsent).where(
                DeadlineExtensionConsent.deal_id == deal.id,
                DeadlineExtensionConsent.new_deadline == int(new_deadline),
                DeadlineExtensionConsent.party_role == "buyer",
            )
        )
    ).scalar_one_or_none()
    seller_consent = (
        await db.execute(
            select(DeadlineExtensionConsent).where(
                DeadlineExtensionConsent.deal_id == deal.id,
                DeadlineExtensionConsent.new_deadline == int(new_deadline),
                DeadlineExtensionConsent.party_role == "seller",
            )
        )
    ).scalar_one_or_none()

    if not buyer_consent or not seller_consent:
        raise ConflictError("Both buyer and seller must consent to the exact new deadline.")

    expected_uuid_hash = agreement_service.compute_deal_uuid_hash(deal.id).lower()
    expected_ag_hash = (deal.agreement_hash or "").lower()

    challenges: dict[str, DeadlineExtensionChallenge] = {}
    for role_label, consent, expected_uid, expected_wallet in (
        ("buyer", buyer_consent, deal.buyer_id, buyer_wallet),
        ("seller", seller_consent, deal.seller_id, seller_wallet),
    ):
        if consent.user_id != expected_uid:
            raise ValueError(f"{role_label.capitalize()} extension consent user ID does not match deal {role_label}.")
        if Web3.to_checksum_address(consent.signer_wallet) != expected_wallet:
            raise ValueError(f"{role_label.capitalize()} extension consent signer wallet does not match deal {role_label}.")
        if int(consent.chain_deal_id) != int(deal.chain_deal_id):
            raise ValueError(f"{role_label.capitalize()} extension consent chainDealId mismatch.")
        if consent.deal_uuid_hash.lower() != expected_uuid_hash:
            raise ValueError(f"{role_label.capitalize()} extension consent dealUuidHash mismatch.")
        if consent.agreement_hash.lower() != expected_ag_hash:
            raise ValueError(f"{role_label.capitalize()} extension consent agreementHash mismatch.")
        if int(consent.current_deadline) != int(expected_current_deadline):
            raise ConflictError(
                f"{role_label.capitalize()} extension consent currentDeadline ({consent.current_deadline}) "
                f"does not match authoritative deal deadline ({expected_current_deadline})."
            )
        if int(consent.new_deadline) != int(new_deadline):
            raise ValueError(f"{role_label.capitalize()} extension consent newDeadline mismatch.")
        if int(consent.chain_id) != int(persisted_chain_id):
            raise ValueError(f"{role_label.capitalize()} extension consent chainId mismatch.")
        if Web3.to_checksum_address(consent.contract_address) != persisted_contract_addr:
            raise ValueError(f"{role_label.capitalize()} extension consent contractAddress mismatch.")

        ch = (
            await db.execute(
                select(DeadlineExtensionChallenge).where(
                    DeadlineExtensionChallenge.nonce == consent.nonce,
                    DeadlineExtensionChallenge.deal_id == deal.id,
                    DeadlineExtensionChallenge.user_id == expected_uid,
                    DeadlineExtensionChallenge.party_role == role_label,
                )
            )
        ).scalar_one_or_none()
        if ch is None or ch.used_at is None:
            raise ValueError(f"Authoritative completed challenge for {role_label} extension consent not found.")

        if (
            int(ch.chain_deal_id) != int(deal.chain_deal_id)
            or ch.deal_uuid_hash.lower() != expected_uuid_hash
            or ch.agreement_hash.lower() != expected_ag_hash
            or int(ch.current_deadline) != int(expected_current_deadline)
            or int(ch.new_deadline) != int(new_deadline)
            or int(ch.chain_id) != int(persisted_chain_id)
            or Web3.to_checksum_address(ch.contract_address) != persisted_contract_addr
        ):
            raise ConflictError(f"{role_label.capitalize()} extension consent belongs to a different or stale challenge.")

        newer_ch = (
            await db.execute(
                select(DeadlineExtensionChallenge.id).where(
                    DeadlineExtensionChallenge.deal_id == deal.id,
                    DeadlineExtensionChallenge.user_id == expected_uid,
                    DeadlineExtensionChallenge.created_at > ch.created_at,
                )
            )
        ).scalars().first()
        if newer_ch is not None:
            raise ConflictError(f"{role_label.capitalize()} extension consent was superseded by a newer challenge.")

        sig_ok = verify_deadline_extension_signature(
            chain_deal_id=int(deal.chain_deal_id),
            deal_uuid_hash=expected_uuid_hash,
            agreement_hash=expected_ag_hash,
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            current_deadline=int(expected_current_deadline),
            new_deadline=int(new_deadline),
            party_role=role_label,
            signer_address=expected_wallet,
            nonce=consent.nonce,
            deadline=consent.deadline,
            signature=consent.signature,
            chain_id=persisted_chain_id,
            contract_address=persisted_contract_addr,
        )
        if not sig_ok:
            raise ValueError(f"{role_label.capitalize()} deadline extension signature failed EIP-712 verification.")

        challenges[role_label] = ch

    # Confirm both party challenges align strictly on identical extension parameters
    b_ch = challenges["buyer"]
    s_ch = challenges["seller"]
    if (
        b_ch.deal_id != s_ch.deal_id
        or int(b_ch.chain_deal_id) != int(s_ch.chain_deal_id)
        or b_ch.deal_uuid_hash.lower() != s_ch.deal_uuid_hash.lower()
        or b_ch.agreement_hash.lower() != s_ch.agreement_hash.lower()
        or int(b_ch.current_deadline) != int(s_ch.current_deadline)
        or int(b_ch.new_deadline) != int(s_ch.new_deadline)
        or int(b_ch.chain_id) != int(s_ch.chain_id)
        or Web3.to_checksum_address(b_ch.contract_address) != Web3.to_checksum_address(s_ch.contract_address)
    ):
        raise ConflictError("Buyer and seller extension consents belong to mismatched challenges.")

    return buyer_consent, seller_consent


async def get_deadline_extension_payload(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    new_deadline: int,
) -> ContractDeadlineExtensionPayloadResponse:
    """
    Retrieve contract-ready payload for CipherTradeEscrowV3.extendDeliveryDeadline.
    """
    validated_new_deadline = validate_unix_timestamp(new_deadline, field_name="New deadline", allow_zero=False)
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.contract_version != "v3":
        raise ValueError("Deadline extension is only supported for V3 escrow contracts.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.on_chain_state != EscrowState.FUNDED:
        raise ConflictError("Deal is not in FUNDED state.")
    if deal.chain_deal_id is None:
        raise ConflictError("Deal is not linked to an on-chain deal ID.")
    if deal.chain_id is None:
        raise ValueError("Deal is missing persisted chain_id.")
    if not deal.contract_address or not Web3.is_address(deal.contract_address):
        raise ValueError("Deal is missing valid persisted contract_address.")

    persisted_chain_id = int(deal.chain_id)
    persisted_contract_addr = Web3.to_checksum_address(deal.contract_address)
    buyer_wallet, seller_wallet, _ = await _load_and_verify_deal_wallets(db, deal, user)

    buyer_consent, seller_consent = await _validate_extension_bilateral_consents(
        db=db,
        deal=deal,
        new_deadline=validated_new_deadline,
        expected_current_deadline=int(deal.deadline_ts),
        buyer_wallet=buyer_wallet,
        seller_wallet=seller_wallet,
        persisted_chain_id=persisted_chain_id,
        persisted_contract_addr=persisted_contract_addr,
    )

    return ContractDeadlineExtensionPayloadResponse(
        deal_id=deal.id,
        chain_deal_id=deal.chain_deal_id,
        new_deadline=validated_new_deadline,
        buyerProof=PartyConsentProofPayload(
            nonce=buyer_consent.nonce,
            deadline=buyer_consent.deadline,
            signature=buyer_consent.signature,
        ),
        sellerProof=PartyConsentProofPayload(
            nonce=seller_consent.nonce,
            deadline=seller_consent.deadline,
            signature=seller_consent.signature,
        ),
        contract_address=persisted_contract_addr,
        chain_id=persisted_chain_id,
    )


async def execute_or_confirm_deadline_extension(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
    new_deadline: int,
    tx_hash: Optional[str] = None,
) -> DeadlineExtension:
    """
    Confirm on-chain execution of a post-funding delivery deadline extension.
    Enforces bilateral EIP-712 consent, challenge binding, mandatory Web3 transaction receipt,
    extendDeliveryDeadline calldata decoding, DeliveryDeadlineExtended event, and getDeal verification.
    CRITICAL: Updates ONLY deadline_ts, strictly preserving original funding agreement_hash and terms.
    """
    clean_tx_hash = _validate_tx_hash(tx_hash)
    target_deadline = validate_unix_timestamp(new_deadline, field_name="New deadline", allow_zero=False)

    conn = await db.connection()
    use_for_update = conn.dialect.name != "sqlite"

    deal_stmt = select(EscrowDeal).where(EscrowDeal.id == deal_id)
    if use_for_update:
        deal_stmt = deal_stmt.with_for_update()
    deal = (await db.execute(deal_stmt)).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    if deal.contract_version != "v3":
        raise ValueError("Deadline extension is only supported for V3 escrow contracts.")
    if deal.chain_deal_id is None:
        raise ConflictError("Deal is not linked to an on-chain deal ID.")
    if deal.chain_id is None:
        raise ValueError("Deal is missing persisted chain_id.")
    if not deal.contract_address or not Web3.is_address(deal.contract_address):
        raise ValueError("Deal is missing valid persisted contract_address.")
    if not deal.agreement_hash:
        raise ValueError("Deal is missing persisted funding agreement_hash.")

    persisted_chain_id = int(deal.chain_id)
    persisted_contract_addr = Web3.to_checksum_address(deal.contract_address)

    # Idempotency check for already-confirmed extension with exact same tx_hash and target deadline
    existing_by_tx = (
        await db.execute(
            select(DeadlineExtension).where(
                DeadlineExtension.deal_id == deal.id,
                func.lower(DeadlineExtension.extension_tx_hash) == clean_tx_hash,
            )
        )
    ).scalar_one_or_none()
    if existing_by_tx is not None:
        if (
            int(existing_by_tx.new_deadline) == target_deadline
            and existing_by_tx.status == "EXECUTED"
            and int(deal.deadline_ts) == target_deadline
        ):
            return existing_by_tx
        raise ConflictError(
            "Transaction hash was already confirmed for a different deadline or superseded extension."
        )

    existing_by_dl = (
        await db.execute(
            select(DeadlineExtension).where(
                DeadlineExtension.deal_id == deal.id,
                DeadlineExtension.new_deadline == target_deadline,
            )
        )
    ).scalar_one_or_none()
    if existing_by_dl is not None:
        raise ConflictError(
            f"Deadline extension to {target_deadline} is already recorded with a different transaction hash."
        )

    if deal.on_chain_state != EscrowState.FUNDED:
        raise ConflictError(f"Deadline extension permitted only in FUNDED state; current: {deal.on_chain_state}")

    old_dl = int(deal.deadline_ts)
    if target_deadline <= old_dl:
        raise ValueError(f"New deadline ({target_deadline}) must be greater than current deadline ({old_dl}).")

    buyer_wallet, seller_wallet, _ = await _load_and_verify_deal_wallets(db, deal, user)

    # Replay protection across all tx tables
    await _ensure_tx_hash_unused(db, clean_tx_hash)

    # Bilateral EIP-712 consent & challenge validation
    buyer_consent, seller_consent = await _validate_extension_bilateral_consents(
        db=db,
        deal=deal,
        new_deadline=target_deadline,
        expected_current_deadline=old_dl,
        buyer_wallet=buyer_wallet,
        seller_wallet=seller_wallet,
        persisted_chain_id=persisted_chain_id,
        persisted_contract_addr=persisted_contract_addr,
    )

    # On-chain RPC verification
    tx, receipt, contract = _verify_v3_tx_and_receipt(
        clean_tx_hash=clean_tx_hash,
        expected_chain_id=persisted_chain_id,
        expected_contract_addr=persisted_contract_addr,
    )

    # Decode and verify extendDeliveryDeadline calldata
    fn_name, fn_args = _decode_v3_tx_input(persisted_contract_addr, tx)
    if fn_name != "extendDeliveryDeadline":
        raise ValueError(f"Expected 'extendDeliveryDeadline' call, got '{fn_name}'.")
    if int(_extract_field(fn_args, "chainDealId")) != int(deal.chain_deal_id):
        raise ValueError("Transaction chainDealId does not match deal.")
    if int(_extract_field(fn_args, "newDeadline")) != target_deadline:
        raise ValueError("Transaction newDeadline does not match requested deadline.")

    call_bp = _extract_field(fn_args, "buyerProof")
    call_sp = _extract_field(fn_args, "sellerProof")
    if (
        not call_bp
        or str(_extract_field(call_bp, "nonce")) != buyer_consent.nonce
        or int(_extract_field(call_bp, "deadline")) != int(buyer_consent.deadline)
    ):
        raise ValueError("Transaction buyerProof does not match persisted buyer consent.")
    if (
        not call_sp
        or str(_extract_field(call_sp, "nonce")) != seller_consent.nonce
        or int(_extract_field(call_sp, "deadline")) != int(seller_consent.deadline)
    ):
        raise ValueError("Transaction sellerProof does not match persisted seller consent.")

    # Verify emitted DeliveryDeadlineExtended event
    try:
        events = contract.events.DeliveryDeadlineExtended().process_receipt(receipt)
    except Exception as exc:
        raise ValueError(
            f"Failed to decode DeliveryDeadlineExtended event from receipt: {scrub_rpc_secrets(str(exc))}"
        ) from exc

    if not events:
        raise ValueError("No DeliveryDeadlineExtended event emitted in transaction.")

    matched_event = None
    for ev in events:
        ev_addr = _extract_field(ev, "address")
        if not ev_addr or Web3.to_checksum_address(str(ev_addr)) != persisted_contract_addr:
            continue
        ev_args = _extract_field(ev, "args") or {}
        if (
            int(_extract_field(ev_args, "chainDealId")) == int(deal.chain_deal_id)
            and int(_extract_field(ev_args, "oldDeadline")) == old_dl
            and int(_extract_field(ev_args, "newDeadline")) == target_deadline
        ):
            matched_event = ev
            break

    if matched_event is None:
        raise ValueError("DeliveryDeadlineExtended event parameters do not match expected deal or deadlines.")

    # Cross-check on-chain deal state via getDeal(chainDealId)
    try:
        on_chain_deal = contract.functions.getDeal(int(deal.chain_deal_id)).call()
    except Exception as exc:
        raise ValueError(f"Failed to read getDeal() from V3 contract: {scrub_rpc_secrets(str(exc))}") from exc

    if not isinstance(on_chain_deal, (tuple, list)) or len(on_chain_deal) != 11:
        raise ValueError("Unexpected response format from V3 getDeal().")

    (
        oc_uuid_hash,
        oc_buyer,
        oc_seller,
        oc_token,
        oc_amount,
        oc_fee_bps,
        oc_treasury,
        oc_deadline,
        oc_state,
        oc_withdrawn,
        oc_ag_hash,
    ) = on_chain_deal

    deal_uuid_hash = agreement_service.compute_deal_uuid_hash(deal.id)
    expected_token = Web3.to_checksum_address(deal.token_address or ETH_SENTINEL_ADDRESS)
    expected_base_units = int(deal.amount_base_units)

    if _bytes32_to_hex(oc_uuid_hash) != deal_uuid_hash.lower():
        raise ValueError("On-chain dealUuidHash does not match deal.")
    if Web3.to_checksum_address(oc_buyer) != buyer_wallet:
        raise ValueError("On-chain buyer does not match deal buyer.")
    if Web3.to_checksum_address(oc_seller) != seller_wallet:
        raise ValueError("On-chain seller does not match deal seller.")
    if Web3.to_checksum_address(oc_token) != expected_token:
        raise ValueError("On-chain token does not match deal token.")
    if int(oc_amount) != expected_base_units:
        raise ValueError("On-chain amount does not match deal base units.")
    if deal.fee_bps is not None and int(oc_fee_bps) != int(deal.fee_bps):
        raise ValueError("On-chain feeBps does not match deal.")
    if deal.treasury_address and Web3.to_checksum_address(oc_treasury) != Web3.to_checksum_address(deal.treasury_address):
        raise ValueError("On-chain treasury does not match deal.")
    if int(oc_deadline) != target_deadline:
        raise ValueError(f"On-chain deadline ({oc_deadline}) does not match target deadline ({target_deadline}).")
    if int(oc_state) != 0:  # State.FUNDED
        raise ValueError(f"On-chain deal is not in FUNDED state (state={oc_state}).")
    if oc_withdrawn is not False:
        raise ValueError("On-chain deal indicates funds already withdrawn.")
    if _bytes32_to_hex(oc_ag_hash) != deal.agreement_hash.lower():
        raise ValueError("On-chain agreementHash mismatch; critical funding invariant violated.")

    now_ts = _now()
    record = DeadlineExtension(
        deal_id=deal.id,
        chain_deal_id=deal.chain_deal_id,
        deal_uuid_hash=deal_uuid_hash,
        agreement_hash=deal.agreement_hash,  # Preserves funding agreement hash
        old_deadline=old_dl,
        new_deadline=target_deadline,
        chain_id=persisted_chain_id,
        contract_address=persisted_contract_addr,
        status="EXECUTED",
        extension_tx_hash=clean_tx_hash,
        executed_at=now_ts,
    )

    try:
        res_deal = await db.execute(
            update(EscrowDeal)
            .where(
                EscrowDeal.id == deal.id,
                EscrowDeal.on_chain_state == EscrowState.FUNDED,
                EscrowDeal.deadline_ts == old_dl,
            )
            .values(deadline_ts=target_deadline, updated_at=now_ts)
            .execution_options(synchronize_session=False)
        )
        if res_deal.rowcount != 1:
            await db.rollback()
            raise ConflictError("Concurrent deadline extension or deal state change detected.")

        db.add(record)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Database integrity conflict: deadline extension or transaction hash already recorded."
        ) from exc
    except SQLAlchemyError:
        await db.rollback()
        raise

    await db.refresh(record)
    await db.refresh(deal)
    return record


async def get_agreement_lifecycle_history(
    db: AsyncSession,
    user: User,
    deal_id: uuid.UUID,
) -> AgreementLifecycleHistoryResponse:
    """
    Retrieve full audit history of amendments and extensions for a deal.
    """
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise NotFoundError("Deal not found.")

    if deal.buyer_id != user.id and deal.seller_id != user.id:
        raise PermissionError("Access denied.")

    amendments = (
        await db.execute(
            select(AgreementAmendment)
            .where(AgreementAmendment.deal_id == deal.id)
            .order_by(AgreementAmendment.agreement_version.asc())
        )
    ).scalars().all()

    extensions = (
        await db.execute(
            select(DeadlineExtension)
            .where(DeadlineExtension.deal_id == deal.id)
            .order_by(
                DeadlineExtension.created_at.asc(),
                DeadlineExtension.old_deadline.asc(),
                DeadlineExtension.new_deadline.asc(),
            )
        )
    ).scalars().all()

    return AgreementLifecycleHistoryResponse(
        deal_id=deal.id,
        current_version=deal.agreement_version or 1,
        current_agreement_hash=deal.agreement_hash or "",
        original_funding_agreement_hash=deal.agreement_hash if deal.on_chain_state is not None else None,
        current_deadline=deal.deadline_ts,
        amendments=[AgreementAmendmentRead.model_validate(a) for a in amendments],
        deadline_extensions=[DeadlineExtensionRead.model_validate(e) for e in extensions],
    )
