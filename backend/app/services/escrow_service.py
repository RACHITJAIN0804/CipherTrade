"""
Escrow verification service.

Interfaces with the CipherTradeEscrow.sol contract via Web3.py to verify
on-chain escrow funding transactions and synchronize deal state.

SECURITY RULES ENFORCED:
  1. A deal is NEVER confirmed solely because the client submits a tx hash.
  2. The backend queries the Ethereum node directly for the receipt and transaction.
  3. Only a mined receipt with status=1 (success) AND verified DealFunded event is accepted.
  4. The transaction sender must match the authenticated buyer's registered wallet address.
  5. The recipient must match the configured escrow contract address.
  6. The event buyer, seller, amount (in wei using Decimal), deadline, and agreement hash
     must strictly match the database deal record.
  7. The contract state is cross-checked using getDeal(dealId).call().
  8. Transactions and on-chain deal IDs must be globally unique across all deals.
  9. Repeated verification of an already-verified deal with the same transaction hash is idempotent.
  10. The chain_deal_id, fund_tx_hash, and on_chain_state=FUNDED are only written
      inside an atomic database commit after all checks pass.
"""
from __future__ import annotations

import logging
import re
import uuid
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import Web3

from app.config import get_settings
from app.core.blockchain import (
    SUPPORTED_CHAIN_IDS,
    get_escrow_contract,
    get_escrow_v2_contract,
    get_escrow_v3_contract,
    get_web3,
    load_contract_abi,
    load_v3_contract_abi,
    resolve_rpc_url_for_chain,
    resolve_v1_contract_address,
    resolve_v2_contract_address,
    resolve_v3_platform_fee_bps,
    resolve_v3_treasury_address,
    sanitize_rpc_url,
    scrub_rpc_secrets,
    verify_v3_onchain_treasury_and_fee_parity,
)
from app.core.token_conversion import from_base_units, to_base_units
from app.core.token_registry import (
    CHAIN_ID_ANVIL,
    CHAIN_ID_SEPOLIA,
    ETH_SENTINEL_ADDRESS,
    TokenConfigurationError,
    TokenRegistryError,
    TokenType,
    UnsupportedChainError,
    get_token_registry,
)
from app.models.models import EscrowDeal, EscrowState, Offer, OfferStatus, Requirement, User
from app.schemas.escrow import EscrowDealCreate
from app.services import agreement_service

logger = logging.getLogger(__name__)


class ConflictError(ValueError):
    """Raised when a transaction hash or on-chain deal ID conflicts with another deal."""
    pass

TX_HASH_REGEX = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _load_abi() -> list | None:
    """Load the contract ABI using the robust path resolver."""
    return load_contract_abi()


def resolve_contract_version(
    currency: str,
    explicit_version: Optional[str] = None,
    deal_version: Optional[str] = None,
    chain_id: Optional[int] = None,
) -> str:
    """
    Authoritatively resolve contract version (v1, v2, v3) for CipherTrade deals.

    Invariants enforced:
      1. Preserved deal identity: If deal_version is already persisted, never reclassify.
      2. Explicit operator/caller intent: If explicit_version is 'v1' or 'v2', preserve it.
      3. Multi-token asset requirement: All non-ETH (ERC-20) deals strictly require V3.
      4. Explicit V3 selection: If explicit_version is 'v3', route to V3.
      5. Configured V3 deployment: If V3 is configured on resolved chain_id, new unversioned ETH deals route to V3.
      6. Configured V2 deployment: If V2 is configured on resolved chain_id, route to V2.
      7. Default fallback: V1.
    """
    if deal_version:
        return deal_version.lower()

    curr = (currency or "ETH").strip().upper()
    exp = explicit_version.lower() if explicit_version else None

    if exp in ("v1", "v2"):
        if curr != "ETH":
            raise ValueError(f"ERC20 token '{curr}' is not supported on legacy {exp.upper()} contracts.")
        return exp

    if curr != "ETH" or exp == "v3":
        return "v3"

    settings = get_settings()
    resolved_chain_id = int(chain_id if chain_id is not None else getattr(settings, "chain_id", CHAIN_ID_ANVIL))
    if resolved_chain_id not in SUPPORTED_CHAIN_IDS:
        raise UnsupportedChainError(f"Unsupported chain_id: {resolved_chain_id}")

    if resolved_chain_id == CHAIN_ID_SEPOLIA:
        has_v3 = bool(getattr(settings, "sepolia_escrow_v3_contract_address", None))
    elif resolved_chain_id == CHAIN_ID_ANVIL:
        has_v3 = bool(
            getattr(settings, "escrow_v3_contract_address", None)
            or getattr(settings, "anvil_escrow_v3_contract_address", None)
        )
    else:
        has_v3 = False
    if has_v3:
        return "v3"

    try:
        has_v2 = bool(resolve_v2_contract_address(resolved_chain_id, settings))
    except ValueError as exc:
        msg = str(exc)
        if "Conflicting" in msg or "local Anvil V2 default" in msg or "Unsupported" in msg:
            raise
        # Preserve downstream HTTP 503 reporting when a malformed single-field V2 address is configured
        has_v2 = True

    if has_v2:
        return "v2"
    return "v1"


def _resolve_offer_draft_chain_id(offer: Offer, settings: Any) -> int:
    """Resolve and validate the target chain_id for a newly created deal from Offer or Settings."""
    raw_offer_cid = getattr(offer, "chain_id", None)
    chain_id = int(raw_offer_cid if raw_offer_cid is not None else settings.chain_id)
    if chain_id not in SUPPORTED_CHAIN_IDS:
        raise UnsupportedChainError(f"Unsupported deal chain_id: {chain_id}")
    return chain_id


def _resolve_deal_chain_id(deal: EscrowDeal, settings: Any, offer: Optional[Offer] = None) -> int:
    """
    Determine the authoritative chain_id for a persisted EscrowDeal.

    - When `deal.chain_id` is persisted, validate against SUPPORTED_CHAIN_IDS and use it strictly
      (never silently override with `settings.chain_id`).
    - When `deal.chain_id` is None:
      * Legacy V1/V2 deals safely fall back to `settings.chain_id` (validated).
      * V3 / non-ETH deals fail closed on Sepolia (`settings.chain_id == 11155111`) or whenever
        persisted deal metadata indicates Sepolia (Sepolia V3 contract or official Sepolia USDC),
        never reinterpreting a Sepolia deal as Anvil. Only legacy/local-dev V3 deals with
        `settings.chain_id == 31337` and non-Sepolia addresses safely fall back to `31337`.
    """
    raw_cid = getattr(deal, "chain_id", None)
    is_v3_deal = (getattr(deal, "contract_version", None) or "").lower() == "v3" or (
        (getattr(deal, "token_symbol", None) or "ETH").strip().upper() != "ETH"
    )
    if raw_cid is None:
        if not is_v3_deal:
            offer_obj = offer
            if offer_obj is None:
                insp = sa_inspect(deal, raiseerr=False)
                if insp is None or "offer" not in insp.unloaded:
                    offer_obj = getattr(deal, "offer", None)
            raw_offer_cid = getattr(offer_obj, "chain_id", None) if offer_obj is not None else None
            if raw_offer_cid is not None:
                try:
                    offer_cid = int(raw_offer_cid)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid offer chain_id '{raw_offer_cid}'.") from exc
                if offer_cid not in SUPPORTED_CHAIN_IDS:
                    raise UnsupportedChainError(f"Unsupported offer chain_id: {offer_cid}")
                return offer_cid

        fallback_cid = int(getattr(settings, "chain_id", CHAIN_ID_ANVIL))
        if fallback_cid not in SUPPORTED_CHAIN_IDS:
            raise UnsupportedChainError(f"Unsupported deal chain_id: {fallback_cid}")

        if is_v3_deal:
            if fallback_cid != CHAIN_ID_ANVIL:
                raise ValueError(f"Persisted V3 deal '{deal.id}' is missing chain_id.")
            offer_obj = offer
            if offer_obj is None:
                insp = sa_inspect(deal, raiseerr=False)
                if insp is None or "offer" not in insp.unloaded:
                    offer_obj = getattr(deal, "offer", None)
            if offer_obj is not None and getattr(offer_obj, "chain_id", None) == CHAIN_ID_SEPOLIA:
                raise ValueError(
                    f"Persisted V3 deal '{deal.id}' references Sepolia offer {offer_obj.id} "
                    "but is missing chain_id."
                )
            # Guard against silently reinterpreting an unchained Sepolia V3 deal as Anvil
            sep_v3 = getattr(settings, "sepolia_escrow_v3_contract_address", None)
            anvil_v3 = getattr(settings, "escrow_v3_contract_address", None) or getattr(
                settings, "anvil_escrow_v3_contract_address", None
            )
            deal_contract = getattr(deal, "contract_address", None)
            if (
                deal_contract
                and sep_v3
                and Web3.is_address(deal_contract)
                and Web3.is_address(sep_v3)
                and Web3.to_checksum_address(deal_contract) == Web3.to_checksum_address(sep_v3)
                and (
                    not anvil_v3
                    or not Web3.is_address(anvil_v3)
                    or Web3.to_checksum_address(anvil_v3) != Web3.to_checksum_address(sep_v3)
                )
            ):
                raise ValueError(
                    f"Persisted V3 deal '{deal.id}' references Sepolia V3 contract {deal_contract} "
                    "but is missing chain_id."
                )
            from app.core.token_registry import SEPOLIA_USDC_OFFICIAL

            deal_token = getattr(deal, "token_address", None)
            if (
                deal_token
                and Web3.is_address(deal_token)
                and Web3.to_checksum_address(deal_token) == Web3.to_checksum_address(SEPOLIA_USDC_OFFICIAL)
            ):
                raise ValueError(
                    f"Persisted V3 deal '{deal.id}' references Sepolia USDC {deal_token} "
                    "but is missing chain_id."
                )
        return fallback_cid

    try:
        cid = int(raw_cid)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid deal chain_id '{raw_cid}'.") from exc

    if cid not in SUPPORTED_CHAIN_IDS:
        raise UnsupportedChainError(f"Unsupported deal chain_id: {cid}")
    return cid


def _get_web3_for_chain(chain_id: int, settings: Any) -> Web3:
    """Connect to the RPC endpoint configured for `chain_id`, preserving no-arg mock compatibility when unchanged."""
    target_rpc = resolve_rpc_url_for_chain(chain_id, settings)
    default_rpc = str(getattr(settings, "web3_rpc_url", "") or "").strip()
    if target_rpc == default_rpc:
        return get_web3()
    return get_web3(rpc_url=target_rpc)


def _resolve_v3_address_strict(
    chain_id: int,
    *,
    allow_unconfigured_local: bool = False,
) -> Optional[str]:
    """
    Resolve V3 escrow contract address strictly via TokenRegistry for `chain_id`.

    On Sepolia (11155111), NEVER swallows errors or falls back to generic/Anvil addresses.
    On Anvil (31337), returns None only when `allow_unconfigured_local=True` and
    TokenRegistry reports TokenConfigurationError (preserving V1/V2-only local setups).
    """
    cid = int(chain_id)
    try:
        registry = get_token_registry()
        return registry.get_v3_contract_address(cid)
    except TokenConfigurationError:
        if cid == CHAIN_ID_ANVIL and allow_unconfigured_local:
            return None
        raise
    except (UnsupportedChainError, TokenRegistryError):
        raise
    except Exception as exc:
        raise RuntimeError(
            f"TokenRegistry failed while resolving V3 contract address for chain_id {cid}: {scrub_rpc_secrets(str(exc))}"
        ) from exc


def _resolve_and_verify_v3_deal_params(
    chain_id: int,
    currency: str,
    settings: Any,
) -> tuple[Any, str, int, str]:
    """
    Authoritatively resolve verified token metadata, V3 contract address, fee_bps,
    and treasury address for V3 deal creation, enforcing live on-chain parity on Sepolia.
    """
    registry = get_token_registry()
    meta = registry.ensure_verified_for_funding(chain_id, currency)
    v3_contract_address = _resolve_v3_address_strict(chain_id, allow_unconfigured_local=False)
    if not v3_contract_address or not Web3.is_address(v3_contract_address):
        raise ValueError(f"Invalid or missing V3 contract address for chain {chain_id}")
    v3_chk = Web3.to_checksum_address(v3_contract_address)

    fee_bps = resolve_v3_platform_fee_bps(settings)
    treasury_address = resolve_v3_treasury_address(chain_id, settings)

    if int(chain_id) == CHAIN_ID_SEPOLIA:
        verify_v3_onchain_treasury_and_fee_parity(
            chain_id=chain_id,
            v3_contract_address=v3_chk,
            expected_treasury=treasury_address,
            expected_fee_bps=fee_bps,
        )

    return meta, v3_chk, fee_bps, treasury_address


def _matches_postgres_unique_constraint(
    exc: IntegrityError,
    expected_constraint_names: tuple[str, ...],
) -> bool:
    """
    Determine whether a PostgreSQL IntegrityError was caused by SQLSTATE 23505
    on one of the explicitly expected constraint names.

    Walks ``exc.orig`` and its explicit ``__cause__`` chain (up to 4 hops)
    because SQLAlchemy's ``AsyncAdapt_asyncpg_dbapi.IntegrityError`` copies
    ``sqlstate``/``pgcode`` onto ``exc.orig`` while keeping ``constraint_name``
    on the wrapped ``asyncpg.exceptions.UniqueViolationError`` at ``orig.__cause__``.
    Never falls back to error message substring matching.
    """
    orig = getattr(exc, "orig", None)
    if orig is None:
        return False

    orig_pgcode = (
        getattr(orig, "pgcode", None)
        or getattr(orig, "sqlstate", None)
        or getattr(getattr(orig, "diag", None), "sqlstate", None)
    )
    if orig_pgcode is not None and str(orig_pgcode) != "23505":
        return False

    seen: set[int] = set()
    curr: Any = orig
    for _ in range(4):
        if curr is None or id(curr) in seen:
            break
        seen.add(id(curr))

        pgcode = (
            getattr(curr, "pgcode", None)
            or getattr(curr, "sqlstate", None)
            or getattr(getattr(curr, "diag", None), "sqlstate", None)
        )
        diag = getattr(curr, "diag", None)
        constraint_name = (
            getattr(diag, "constraint_name", None)
            or getattr(curr, "constraint_name", None)
        )
        if (
            pgcode is not None
            and str(pgcode) == "23505"
            and isinstance(constraint_name, str)
            and constraint_name.strip().lower() in expected_constraint_names
        ):
            return True

        curr = getattr(curr, "__cause__", None)

    return False


def _is_offer_id_uniqueness_collision(exc: IntegrityError, dialect_name: str) -> bool:
    """
    Determine whether an IntegrityError was demonstrably caused by a uniqueness
    constraint violation on EscrowDeal.offer_id. Fails closed on any unknown driver,
    missing metadata, or unrelated constraint violations.
    """
    orig = getattr(exc, "orig", None)
    if orig is None:
        return False

    if dialect_name == "sqlite":
        # Check SQLite driver error code/name if available
        errorname = getattr(orig, "sqlite_errorname", None)
        errorcode = getattr(orig, "sqlite_errorcode", None)
        if errorname is not None and errorname != "SQLITE_CONSTRAINT_UNIQUE":
            return False
        if errorcode is not None and errorcode not in (19, 2067):
            return False

        # SQLite error message format: "UNIQUE constraint failed: escrow_deals.offer_id"
        msg = str(orig).lower()
        if "unique constraint failed:" in msg:
            target = msg.split("unique constraint failed:")[-1].strip()
            cols = [c.strip() for c in target.split(",")]
            if len(cols) == 1 and (cols[0] == "escrow_deals.offer_id" or cols[0].endswith(".offer_id")):
                return True
        return False

    elif dialect_name in ("postgresql", "asyncpg"):
        return _matches_postgres_unique_constraint(
            exc,
            ("escrow_deals_offer_id_key", "uq_escrow_deals_offer_id"),
        )

    # Fail closed on any other / unknown dialect
    return False


def _validate_existing_draft_deal(
    existing_deal: EscrowDeal,
    expected_offer_id: uuid.UUID,
    expected_buyer_id: uuid.UUID,
    expected_seller_id: uuid.UUID,
    expected_currency: str,
    expected_contract_version: str,
    expected_chain_id: Optional[int],
    expected_amount_base_units: Optional[str],
    expected_token_address: Optional[str],
) -> None:
    """
    Validate that an existing draft deal strictly matches the expected commercial
    and cryptographic parameters for an offer, failing closed on conflicting records.
    """
    if existing_deal.offer_id != expected_offer_id:
        raise ValueError(
            f"Conflicting draft deal: offer mismatch ({existing_deal.offer_id} != {expected_offer_id})."
        )
    if existing_deal.buyer_id != expected_buyer_id:
        raise ValueError(
            f"Conflicting draft deal: buyer mismatch ({existing_deal.buyer_id} != {expected_buyer_id})."
        )
    if existing_deal.seller_id != expected_seller_id:
        raise ValueError(
            f"Conflicting draft deal: seller mismatch ({existing_deal.seller_id} != {expected_seller_id})."
        )
    if existing_deal.token_symbol != expected_currency:
        raise ValueError(
            f"Conflicting draft deal: currency mismatch ({existing_deal.token_symbol} != {expected_currency})."
        )
    if existing_deal.contract_version != expected_contract_version:
        raise ValueError(
            f"Conflicting draft deal: contract version mismatch ({existing_deal.contract_version} != {expected_contract_version})."
        )
    if expected_chain_id is not None and existing_deal.chain_id != expected_chain_id:
        raise ValueError(
            f"Conflicting draft deal: chain ID mismatch ({existing_deal.chain_id} != {expected_chain_id})."
        )
    if expected_amount_base_units is not None and existing_deal.amount_base_units:
        if str(existing_deal.amount_base_units) != str(expected_amount_base_units):
            raise ValueError(
                f"Conflicting draft deal: amount mismatch ({existing_deal.amount_base_units} != {expected_amount_base_units})."
            )
    if expected_token_address is not None and existing_deal.token_address:
        if Web3.to_checksum_address(existing_deal.token_address) != Web3.to_checksum_address(expected_token_address):
            raise ValueError("Conflicting draft deal: token address mismatch.")


async def get_or_create_draft_deal(
    db: AsyncSession,
    offer_id: uuid.UUID,
    requesting_user: Optional[User] = None,
    explicit_version: Optional[str] = None,
) -> EscrowDeal:
    """
    Retrieve an existing EscrowDeal or create a stable V3/V2/V1 draft deal for an accepted offer.
    Guarantees that a draft deal has exactly one persisted UUID before consent is issued or signed.
    Enforces idempotency and concurrency protection against duplicate deal creation.
    """
    from sqlalchemy.orm import selectinload

    stmt_offer = (
        select(Offer)
        .where(Offer.id == offer_id)
        .options(
            selectinload(Offer.requirement).selectinload(Requirement.buyer),
            selectinload(Offer.seller),
            selectinload(Offer.escrow_deal),
        )
    )
    offer = (await db.execute(stmt_offer)).scalar_one_or_none()
    if offer is None:
        raise ValueError("Offer not found.")

    if offer.status != OfferStatus.ACCEPTED:
        raise ValueError("Only accepted offers can initiate or participate in escrow.")

    requirement = offer.requirement
    if requirement is None:
        raise ValueError("Parent requirement for offer not found.")

    buyer = requirement.buyer
    seller = offer.seller
    if buyer is None or seller is None:
        raise ValueError("Buyer or seller account not found.")

    if requesting_user is not None:
        if requesting_user.id != buyer.id and requesting_user.id != seller.id:
            raise PermissionError("Access denied: You are neither the buyer nor the seller of this offer.")

    settings = get_settings()
    currency = (offer.currency or getattr(offer, "token_symbol", None) or "ETH").strip().upper()
    chain_id = _resolve_offer_draft_chain_id(offer, settings)

    contract_version = resolve_contract_version(
        currency=currency,
        explicit_version=explicit_version or getattr(offer, "contract_version", None),
        chain_id=chain_id,
    )
    is_v3 = (contract_version == "v3")

    # Resolve token metadata authoritatively
    if is_v3:
        meta, v3_contract_address, fee_bps, treasury_address = _resolve_and_verify_v3_deal_params(
            chain_id, currency, settings
        )
        decimals = meta.decimals
        token_address = meta.token_address
    else:
        meta = None
        v3_contract_address = None
        fee_bps = None
        treasury_address = None
        decimals = getattr(offer, "token_decimals", None) or 18
        token_address = getattr(offer, "token_address", None) or ETH_SENTINEL_ADDRESS

    # Authoritative base units & legacy amounts
    if offer.price_base_units:
        authoritative_base_units = str(offer.price_base_units)
    else:
        authoritative_base_units = str(to_base_units(offer.price_eth, decimals))

    if offer.price_eth is not None:
        authoritative_amount = float(offer.price_eth)
    else:
        authoritative_amount = float(from_base_units(authoritative_base_units, decimals))

    authoritative_deadline = int(offer.delivery_deadline)
    expected_currency = meta.symbol if meta else currency

    # Idempotency: return existing deal if one has already been created for this offer
    stmt_existing = select(EscrowDeal).where(EscrowDeal.offer_id == offer.id)
    existing_deal = (await db.execute(stmt_existing)).scalar_one_or_none()
    if existing_deal is not None:
        _validate_existing_draft_deal(
            existing_deal=existing_deal,
            expected_offer_id=offer.id,
            expected_buyer_id=buyer.id,
            expected_seller_id=seller.id,
            expected_currency=expected_currency,
            expected_contract_version=contract_version,
            expected_chain_id=chain_id,
            expected_amount_base_units=authoritative_base_units,
            expected_token_address=token_address,
        )
        return existing_deal

    if is_v3:
        buyer_wallet = Web3.to_checksum_address(buyer.wallet_address) if buyer and buyer.wallet_address else None
        seller_wallet = Web3.to_checksum_address(seller.wallet_address) if seller and seller.wallet_address else None
        if not buyer_wallet or not seller_wallet:
            raise ValueError(
                "Both buyer and seller must have verified wallet addresses linked before agreement consent can be generated."
            )

        draft_deal_id = uuid.uuid4()
        canonical_hash = agreement_service.hash_v3_agreement_terms(
            deal_id=str(draft_deal_id),
            agreement_version=1,
            previous_agreement_hash="0x" + "0" * 64,
            offer_id=str(offer.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=token_address,
            amount_base_units=int(authoritative_base_units),
            fee_bps=fee_bps,
            treasury_address=treasury_address,
            delivery_deadline=authoritative_deadline,
        )

        deal = EscrowDeal(
            id=draft_deal_id,
            offer_id=offer.id,
            buyer_id=buyer.id,
            seller_id=seller.id,
            amount_eth=authoritative_amount,
            deadline_ts=authoritative_deadline,
            agreement_hash=canonical_hash,
            chain_id=chain_id,
            token_address=token_address,
            token_symbol=meta.symbol,
            token_decimals=decimals,
            amount_base_units=str(authoritative_base_units),
            fee_bps=fee_bps,
            treasury_address=treasury_address,
            agreement_version=1,
            previous_agreement_hash="0x0000000000000000000000000000000000000000000000000000000000000000",
            contract_version="v3",
            contract_address=v3_contract_address,
            on_chain_state=None,
        )
    else:
        _, authoritative_hash = agreement_service.generate_canonical_hash_for_entities(
            offer, requirement
        )
        deal = EscrowDeal(
            offer_id=offer.id,
            buyer_id=buyer.id,
            seller_id=seller.id,
            chain_id=chain_id,
            amount_eth=authoritative_amount,
            deadline_ts=authoritative_deadline,
            agreement_hash=authoritative_hash,
            contract_version=contract_version,
            on_chain_state=None,
        )

    try:
        # SQLite / aiosqlite DBAPI does not emit BEGIN to SQLite on SELECT statements,
        # which causes RELEASE SAVEPOINT to autocommit to the database.
        # Ensure SQLite has emitted an explicit BEGIN so the outer transaction remains open.
        conn = await db.connection()
        dialect_name = conn.dialect.name
        if dialect_name == "sqlite":
            try:
                from sqlalchemy import text
                from sqlalchemy.exc import OperationalError
                await db.execute(text("BEGIN"))
            except OperationalError as err:
                if "cannot start a transaction within a transaction" not in str(err).lower():
                    raise

        async with db.begin_nested():
            db.add(deal)
            await db.flush()
        return deal
    except IntegrityError as exc:
        conn = await db.connection()
        dialect_name = conn.dialect.name
        if not _is_offer_id_uniqueness_collision(exc, dialect_name):
            raise

        # Savepoint rolled back automatically by begin_nested(); caller's outer transaction intact.
        # Confirmed offer_id uniqueness collision: fetch existing persisted record and validate
        stmt_winner = select(EscrowDeal).where(EscrowDeal.offer_id == offer.id)
        existing_deal = (await db.execute(stmt_winner)).scalar_one_or_none()
        if existing_deal is None:
            raise
        _validate_existing_draft_deal(
            existing_deal=existing_deal,
            expected_offer_id=offer.id,
            expected_buyer_id=buyer.id,
            expected_seller_id=seller.id,
            expected_currency=expected_currency,
            expected_contract_version=contract_version,
            expected_chain_id=chain_id,
            expected_amount_base_units=authoritative_base_units,
            expected_token_address=token_address,
        )
        return existing_deal


async def create_escrow_deal_record(
    db: AsyncSession,
    buyer_id: uuid.UUID,
    seller_id: uuid.UUID,
    data: EscrowDealCreate,
    offer: Optional[Offer] = None,
    requirement: Optional[Requirement] = None,
) -> EscrowDeal:
    """
    Create or retrieve the off-chain EscrowDeal row linked to an accepted Offer.
    The agreement hash, amount, and deadline are derived authoritatively from the
    database Offer and Requirement records, rejecting any client-supplied tampering (Phase 5D.2).
    """
    from sqlalchemy.orm import selectinload

    if offer is None:
        stmt_offer = (
            select(Offer)
            .where(Offer.id == data.offer_id)
            .options(selectinload(Offer.requirement))
        )
        offer = (await db.execute(stmt_offer)).scalar_one_or_none()
        if offer is None:
            raise ValueError("Offer not found.")
        requirement = offer.requirement

    if requirement is None:
        stmt_req = select(Requirement).where(Requirement.id == offer.requirement_id)
        requirement = (await db.execute(stmt_req)).scalar_one_or_none()
        if requirement is None:
            raise ValueError("Requirement not found.")

    # Idempotency check: if an escrow deal already exists, validate parameters and return it
    stmt_existing = select(EscrowDeal).where(EscrowDeal.offer_id == data.offer_id)
    existing_deal = (await db.execute(stmt_existing)).scalar_one_or_none()
    if existing_deal is not None:
        if data.currency is not None and data.currency.strip().upper() != existing_deal.token_symbol:
            raise ValueError(
                f"Unauthorized override attempt: client-supplied currency ({data.currency}) does not match existing deal currency ({existing_deal.token_symbol})."
            )
        if data.token_address is not None and existing_deal.token_address:
            if Web3.to_checksum_address(data.token_address) != Web3.to_checksum_address(existing_deal.token_address):
                raise ValueError("Unauthorized override attempt: client-supplied token_address does not match existing deal.")
        if data.amount_base_units is not None and existing_deal.amount_base_units:
            if str(data.amount_base_units) != str(existing_deal.amount_base_units):
                raise ValueError("Unauthorized override attempt: client-supplied amount_base_units does not match existing deal.")
        if data.agreement_hash is not None and existing_deal.agreement_hash:
            if data.agreement_hash.lower() != existing_deal.agreement_hash.lower():
                raise ValueError("Unauthorized override attempt: client-supplied agreement_hash does not match existing deal.")
        if data.deadline_ts is not None and data.deadline_ts != existing_deal.deadline_ts:
            raise ValueError("Unauthorized override attempt: client-supplied deadline_ts does not match existing deal.")
        return existing_deal

    settings = get_settings()
    currency = (offer.currency or getattr(offer, "token_symbol", None) or "ETH").strip().upper()
    chain_id = _resolve_offer_draft_chain_id(offer, settings)

    contract_version = resolve_contract_version(
        currency=currency,
        explicit_version=getattr(data, "contract_version", None) or getattr(offer, "contract_version", None),
        chain_id=chain_id,
    )
    is_v3 = (contract_version == "v3")

    # Token metadata resolution and funding authorization
    if is_v3:
        meta, v3_contract_address, fee_bps, treasury_address = _resolve_and_verify_v3_deal_params(
            chain_id, currency, settings
        )
        decimals = meta.decimals
        token_address = meta.token_address
    else:
        meta = None
        v3_contract_address = None
        fee_bps = None
        treasury_address = None
        decimals = getattr(offer, "token_decimals", None) or 18
        token_address = getattr(offer, "token_address", None) or ETH_SENTINEL_ADDRESS

    # 1. Authoritative base units & legacy amounts
    if offer.price_base_units:
        authoritative_base_units = str(offer.price_base_units)
    else:
        authoritative_base_units = str(to_base_units(offer.price_eth, decimals))

    if offer.price_eth is not None:
        authoritative_amount = float(offer.price_eth)
    else:
        authoritative_amount = float(from_base_units(authoritative_base_units, decimals))

    authoritative_deadline = int(offer.delivery_deadline)

    # 2. Canonical agreement hash computation
    if is_v3:
        deal_id = uuid.uuid4()
        buyer = await db.get(User, buyer_id)
        seller = await db.get(User, seller_id)
        buyer_wallet = Web3.to_checksum_address(buyer.wallet_address) if buyer and buyer.wallet_address else None
        seller_wallet = Web3.to_checksum_address(seller.wallet_address) if seller and seller.wallet_address else None
        if not buyer_wallet or not seller_wallet:
            raise ValueError("Both buyer and seller must have verified wallet addresses linked before agreement consent can be generated.")

        canonical_hash = agreement_service.hash_v3_agreement_terms(
            deal_id=str(deal_id),
            agreement_version=1,
            previous_agreement_hash="0x" + "0" * 64,
            offer_id=str(offer.id),
            buyer_address=buyer_wallet,
            seller_address=seller_wallet,
            token_address=token_address,
            amount_base_units=int(authoritative_base_units),
            fee_bps=fee_bps,
            treasury_address=treasury_address,
            delivery_deadline=authoritative_deadline,
        )
    else:
        deal_id = None
        _, authoritative_hash = agreement_service.generate_canonical_hash_for_entities(
            offer, requirement
        )
        canonical_hash = authoritative_hash

    # 3. Explicitly reject unauthorized overrides of authoritative fields
    if data.agreement_hash is not None and data.agreement_hash.lower() != canonical_hash.lower():
        raise ValueError(
            "Unauthorized override attempt: client-supplied agreement_hash does not match backend canonical agreement hash."
        )

    if data.deadline_ts is not None and data.deadline_ts != authoritative_deadline:
        raise ValueError(
            f"Unauthorized override attempt: client-supplied deadline_ts ({data.deadline_ts}) does not match accepted offer deadline ({authoritative_deadline})."
        )

    if data.currency is not None and data.currency.strip().upper() != currency:
        raise ValueError(
            f"Unauthorized override attempt: client-supplied currency ({data.currency}) does not match accepted offer currency ({currency})."
        )

    if data.token_address is not None:
        if Web3.to_checksum_address(data.token_address) != Web3.to_checksum_address(token_address):
            raise ValueError(
                f"Unauthorized override attempt: client-supplied token_address ({data.token_address}) does not match authoritative token address ({token_address})."
            )

    if data.token_decimals is not None and data.token_decimals != decimals:
        raise ValueError(
            f"Unauthorized override attempt: client-supplied token_decimals ({data.token_decimals}) does not match authoritative token decimals ({decimals})."
        )

    if data.amount_base_units is not None:
        if str(data.amount_base_units) != str(authoritative_base_units):
            raise ValueError(
                f"Unauthorized override attempt: client-supplied amount_base_units ({data.amount_base_units}) does not match accepted offer price ({authoritative_base_units})."
            )

    if data.amount_eth is not None:
        supplied_bu = to_base_units(data.amount_eth, decimals)
        if supplied_bu != int(authoritative_base_units):
            raise ValueError(
                f"Unauthorized override attempt: client-supplied amount_eth ({data.amount_eth}) does not match accepted offer price ({authoritative_amount})."
            )

    if data.amount is not None:
        supplied_bu = to_base_units(data.amount, decimals)
        if supplied_bu != int(authoritative_base_units):
            raise ValueError(
                f"Unauthorized override attempt: client-supplied amount ({data.amount}) does not match accepted offer price ({authoritative_amount})."
            )

    if is_v3:
        deal = EscrowDeal(
            id=deal_id,
            offer_id=data.offer_id,
            buyer_id=buyer_id,
            seller_id=seller_id,
            amount_eth=authoritative_amount,
            deadline_ts=authoritative_deadline,
            agreement_hash=canonical_hash,
            chain_id=chain_id,
            token_address=token_address,
            token_symbol=meta.symbol,
            token_decimals=decimals,
            amount_base_units=str(authoritative_base_units),
            fee_bps=fee_bps,
            treasury_address=treasury_address,
            agreement_version=1,
            previous_agreement_hash="0x0000000000000000000000000000000000000000000000000000000000000000",
            contract_version="v3",
            contract_address=v3_contract_address,
            on_chain_state=None,
        )
    else:
        deal = EscrowDeal(
            offer_id=data.offer_id,
            buyer_id=buyer_id,
            seller_id=seller_id,
            chain_id=chain_id,
            amount_eth=authoritative_amount,
            deadline_ts=authoritative_deadline,
            agreement_hash=canonical_hash,
            contract_version=contract_version,
            on_chain_state=None,
        )
    db.add(deal)
    await db.commit()
    await db.refresh(deal)
    return deal


async def _load_deal_offer_for_chain_resolution(db: AsyncSession, deal: EscrowDeal) -> Optional[Offer]:
    """Return deal.offer when already loaded or fetch Offer safely when deal.chain_id is missing."""
    if getattr(deal, "chain_id", None) is not None:
        return None
    insp = sa_inspect(deal, raiseerr=False)
    if insp is None or "offer" not in insp.unloaded:
        return getattr(deal, "offer", None)
    if getattr(deal, "offer_id", None) is not None and db is not None and hasattr(db, "execute"):
        return (await db.execute(select(Offer).where(Offer.id == deal.offer_id))).scalar_one_or_none()
    return None


async def verify_funding_transaction(
    db: AsyncSession,
    deal: EscrowDeal,
    tx_hash: str,
    buyer: User,
) -> EscrowDeal:
    """
    Verify an on-chain funding transaction and update the deal record.

    Performs full independent verification against the Ethereum node.
    """
    settings = get_settings()
    resolved_offer = await _load_deal_offer_for_chain_resolution(db, deal)
    effective_chain_id = _resolve_deal_chain_id(deal, settings, offer=resolved_offer)

    if effective_chain_id == CHAIN_ID_SEPOLIA:
        _resolve_v3_address_strict(CHAIN_ID_SEPOLIA, allow_unconfigured_local=False)
    else:
        v1_cfg = resolve_v1_contract_address(effective_chain_id, settings)
        v2_cfg = resolve_v2_contract_address(effective_chain_id, settings)
        v3_cfg = _resolve_v3_address_strict(effective_chain_id, allow_unconfigured_local=True)
        if not (v1_cfg or v2_cfg or v3_cfg):
            raise ValueError(
                "Blockchain verification is not configured. "
                "Set ESCROW_CONTRACT_ADDRESS in environment."
            )

    # 1. Validate transaction hash format
    if not isinstance(tx_hash, str) or not TX_HASH_REGEX.match(tx_hash):
        raise ValueError("Invalid transaction hash format. Expected 0x followed by 64 hex characters.")

    clean_tx_hash = tx_hash.lower()

    # 2. Idempotency and state check
    if deal.on_chain_state == EscrowState.FUNDED and deal.fund_tx_hash == clean_tx_hash:
        logger.info("Deal %s already verified with tx %s (idempotent response)", deal.id, clean_tx_hash)
        return deal

    if deal.on_chain_state is not None and deal.on_chain_state != EscrowState.FUNDED:
        raise ValueError(f"Deal is already in state '{deal.on_chain_state.value}' and cannot be funded.")

    if deal.fund_tx_hash and deal.fund_tx_hash != clean_tx_hash:
        raise ValueError("Deal is already funded with a different transaction hash.")

    # 3. Authorization check
    if deal.buyer_id != buyer.id:
        raise PermissionError("Only the buyer who created this deal can verify its funding.")

    if not buyer.wallet_address:
        raise ValueError("Buyer does not have a registered wallet address. Please update your profile with your wallet address.")

    try:
        buyer_wallet = Web3.to_checksum_address(buyer.wallet_address)
    except Exception:
        raise ValueError("Buyer's registered wallet address is invalid.")

    # 4. Duplicate transaction hash check across deals
    stmt = select(EscrowDeal).where(EscrowDeal.fund_tx_hash == clean_tx_hash, EscrowDeal.id != deal.id)
    existing_deal = (await db.execute(stmt)).scalar_one_or_none()
    if existing_deal:
        raise ConflictError(f"Transaction hash is already associated with another escrow deal ({existing_deal.id}).")

    # 5. Connect to blockchain RPC for deal's authoritative chain
    w3 = _get_web3_for_chain(effective_chain_id, settings)
    try:
        connected = bool(w3.is_connected())
    except Exception as exc:
        raise ValueError(f"Unable to connect to blockchain RPC node: {scrub_rpc_secrets(str(exc))}") from exc
    if not connected:
        raise ValueError("Unable to connect to blockchain RPC node.")

    # 6. Verify chain ID matches persisted deal chain ID
    try:
        current_chain_id = w3.eth.chain_id
    except Exception as exc:
        raise ValueError(f"Failed to query chain ID from RPC: {scrub_rpc_secrets(str(exc))}") from exc

    if current_chain_id != effective_chain_id:
        raise ValueError(f"Chain ID mismatch. Expected {effective_chain_id}, got {current_chain_id}.")

    # 7. Fetch transaction and receipt
    try:
        tx = w3.eth.get_transaction(clean_tx_hash)
    except Exception:
        raise ValueError("Transaction not found on chain.")

    if tx is None or tx.get("blockNumber") is None:
        raise ValueError("Transaction is still pending and has not been mined yet.")

    tx_chain_id = tx.get("chainId") if isinstance(tx, dict) or hasattr(tx, "get") else None
    if isinstance(tx_chain_id, int) and tx_chain_id != effective_chain_id:
        raise ValueError(f"Transaction chain ID mismatch. Expected {effective_chain_id}, got {tx_chain_id}.")

    try:
        receipt = w3.eth.get_transaction_receipt(clean_tx_hash)
    except Exception:
        raise ValueError("Transaction receipt not found on chain.")

    if receipt is None or (receipt.get("blockNumber") if isinstance(receipt, dict) or hasattr(receipt, "get") else getattr(receipt, "blockNumber", None)) is None:
        raise ValueError("Transaction is still pending.")

    # 8. Verify receipt status is success
    receipt_status = receipt.get("status") if isinstance(receipt, dict) or hasattr(receipt, "get") else getattr(receipt, "status", None)
    if receipt_status != 1:
        raise ValueError("Transaction failed on chain (status 0).")

    # 9. Verify destination contract address on deal's chain
    v1_address = resolve_v1_contract_address(effective_chain_id, settings)
    v2_address = resolve_v2_contract_address(effective_chain_id, settings)
    v3_address = _resolve_v3_address_strict(
        effective_chain_id,
        allow_unconfigured_local=(effective_chain_id == CHAIN_ID_ANVIL and deal.contract_version != "v3"),
    )

    tx_to = tx.get("to") if isinstance(tx, dict) or hasattr(tx, "get") else getattr(tx, "to", None)
    if not tx_to:
        raise ValueError("Transaction destination is missing.")
    tx_to_checksum = Web3.to_checksum_address(tx_to)

    is_v3 = False
    is_v2 = False
    if v3_address and tx_to_checksum == v3_address:
        is_v3 = True
        contract_address = v3_address
        contract_version = "v3"
    elif v2_address and tx_to_checksum == v2_address:
        if deal.contract_version == "v3":
            raise ValueError("V3 deal cannot be verified against a V2 contract address.")
        is_v2 = True
        contract_address = v2_address
        contract_version = "v2"
    elif v1_address and tx_to_checksum == v1_address:
        if deal.contract_version == "v3":
            raise ValueError("V3 deal cannot be verified against a V1 contract address.")
        is_v2 = False
        contract_address = v1_address
        contract_version = "v1"
    else:
        raise ValueError("Transaction destination does not match any configured escrow contract address.")

    if is_v3 and deal.contract_address:
        if Web3.to_checksum_address(deal.contract_address) != contract_address:
            raise ValueError(
                f"Persisted V3 contract address ({deal.contract_address}) does not match configured "
                f"chain {effective_chain_id} V3 contract ({contract_address})."
            )

    # Also verify receipt destination contract address if present
    receipt_to = receipt.get("to") if isinstance(receipt, dict) or hasattr(receipt, "get") else getattr(receipt, "to", None)
    if receipt_to and Web3.to_checksum_address(receipt_to) != contract_address:
        raise ValueError("Receipt destination does not match the configured escrow contract address.")

    # 10. Verify transaction sender matches buyer wallet
    raw_from = tx.get("from") if isinstance(tx, dict) or hasattr(tx, "get") else getattr(tx, "from", None)
    if not raw_from:
        raise ValueError("Transaction has no sender.")
    tx_from = Web3.to_checksum_address(raw_from)
    if tx_from != buyer_wallet:
        raise ValueError("Transaction sender does not match the buyer's registered wallet address.")

    # 11. Decode DealFunded event
    if is_v3:
        contract = get_escrow_v3_contract(w3, contract_address, chain_id=effective_chain_id)
    elif is_v2:
        contract = get_escrow_v2_contract(w3, chain_id=effective_chain_id)
    else:
        contract = get_escrow_contract(w3, chain_id=effective_chain_id)
    if contract is None:
        raise ValueError("Escrow contract could not be loaded or ABI artifact is missing.")

    try:
        events = contract.events.DealFunded().process_receipt(receipt)
    except Exception as exc:
        raise ValueError(f"Failed to decode events from receipt: {scrub_rpc_secrets(str(exc))}") from exc

    if not events:
        raise ValueError("No DealFunded event emitted in this transaction.")

    event_record = events[0]
    event_args = event_record["args"]

    if Web3.to_checksum_address(event_record["address"]) != contract_address:
        raise ValueError("DealFunded event was not emitted by the configured escrow contract.")

    # 12. Extract on-chain deal ID and ensure uniqueness
    if is_v3 or is_v2:
        chain_deal_id = int(event_args["chainDealId"])
        # Verify deal UUID mapping
        if is_v2:
            event_deal_uuid = str(event_args.get("dealUuid", ""))
            if event_deal_uuid != str(deal.id):
                raise ValueError(f"Event deal UUID ({event_deal_uuid}) does not match deal ID ({deal.id}).")
        expected_uuid_hash = Web3.keccak(text=str(deal.id))
        event_uuid_hash = event_args.get("dealUuidHash")
        if isinstance(event_uuid_hash, (bytes, bytearray)):
            if event_uuid_hash != expected_uuid_hash:
                raise ValueError("Event dealUuidHash mismatch.")
        elif str(event_uuid_hash).lower() != expected_uuid_hash.hex().lower():
            raise ValueError("Event dealUuidHash mismatch.")
    else:
        chain_deal_id = int(event_args["dealId"])

    stmt_chain = select(EscrowDeal).where(EscrowDeal.chain_deal_id == chain_deal_id, EscrowDeal.id != deal.id)
    other_chain_deal = (await db.execute(stmt_chain)).scalar_one_or_none()
    if other_chain_deal:
        raise ConflictError(f"On-chain deal ID {chain_deal_id} is already linked to another escrow deal ({other_chain_deal.id}).")

    # 13. Verify buyer address in event
    event_buyer = Web3.to_checksum_address(event_args["buyer"])
    if event_buyer != buyer_wallet:
        raise ValueError("Event buyer address does not match buyer's registered wallet.")

    # 14. Verify seller address in event against registered seller wallet
    event_seller = Web3.to_checksum_address(event_args["seller"])
    seller = await db.get(User, deal.seller_id)
    if not seller or not seller.wallet_address:
        raise ValueError(
            "Seller does not have a registered wallet address. "
            "The seller must connect and register their wallet before escrow funding can be verified."
        )
    if Web3.to_checksum_address(seller.wallet_address) != event_seller:
        raise ValueError(
            f"Event seller address ({event_seller}) does not match seller's registered wallet address ({seller.wallet_address})."
        )

    # 14.5. Additional V3 Event Argument Checks
    if is_v3:
        event_token = Web3.to_checksum_address(event_args["token"])
        expected_token = Web3.to_checksum_address(deal.token_address or ETH_SENTINEL_ADDRESS)
        if event_token != expected_token:
            raise ValueError(f"Event token mismatch. Expected {expected_token}, got {event_token}.")

        if deal.fee_bps is not None and int(event_args["feeBps"]) != deal.fee_bps:
            raise ValueError(f"Fee BPS mismatch. Expected {deal.fee_bps}, got {event_args['feeBps']}.")

        if deal.treasury_address is not None:
            if Web3.to_checksum_address(event_args["treasury"]) != Web3.to_checksum_address(deal.treasury_address):
                raise ValueError(f"Event treasury mismatch. Expected {deal.treasury_address}, got {event_args['treasury']}.")

        expected_ag_version = getattr(deal, "agreement_version", 1) or 1
        if int(event_args.get("agreementVersion", 0)) != expected_ag_version:
            raise ValueError(f"Event agreementVersion mismatch. Expected {expected_ag_version}, got {event_args.get('agreementVersion')}.")
    else:
        expected_token = Web3.to_checksum_address(ETH_SENTINEL_ADDRESS)

    # 15. Verify amount using exact base units (removing hardcoded 10**18 Decimal math)
    expected_base_units = int(deal.amount_base_units) if deal.amount_base_units else int(Decimal(str(deal.amount_eth)) * Decimal(10**18))
    event_amount = int(event_args["amount"])
    if event_amount != expected_base_units:
        raise ValueError(f"Amount mismatch. Deal amount is {expected_base_units} base units, event has {event_amount} base units.")

    if is_v3:
        if expected_token == Web3.to_checksum_address(ETH_SENTINEL_ADDRESS):
            tx_value = int(tx.get("value", 0) if isinstance(tx, dict) or hasattr(tx, "get") else getattr(tx, "value", 0))
            if tx_value != expected_base_units:
                raise ValueError(f"Transaction value mismatch. Expected {expected_base_units} wei, got {tx_value} wei.")
        else:
            tx_value = int(tx.get("value", 0) if isinstance(tx, dict) or hasattr(tx, "get") else getattr(tx, "value", 0))
            if tx_value != 0:
                raise ValueError(f"Transaction value must be 0 for ERC20 token funding, got {tx_value}.")

            erc20_abi = [
                {
                    "anonymous": False,
                    "inputs": [
                        {"indexed": True, "name": "from", "type": "address"},
                        {"indexed": True, "name": "to", "type": "address"},
                        {"indexed": False, "name": "value", "type": "uint256"},
                    ],
                    "name": "Transfer",
                    "type": "event",
                }
            ]
            erc20_contract = w3.eth.contract(address=expected_token, abi=erc20_abi)
            try:
                transfer_events = erc20_contract.events.Transfer().process_receipt(receipt)
            except Exception as exc:
                raise ValueError(f"Failed to decode ERC20 Transfer events from receipt: {exc}")

            found_transfer = False
            for t_ev in transfer_events:
                t_args = t_ev["args"]
                if (
                    Web3.to_checksum_address(t_ev["address"]) == expected_token
                    and Web3.to_checksum_address(t_args["from"]) == buyer_wallet
                    and Web3.to_checksum_address(t_args["to"]) == contract_address
                    and int(t_args["value"]) == expected_base_units
                ):
                    found_transfer = True
                    break

            if not found_transfer:
                raise ValueError(
                    f"No matching ERC20 Transfer event found from buyer ({buyer_wallet}) to V3 contract ({contract_address}) for {expected_base_units} base units."
                )
    else:
        tx_value = int(tx["value"])
        if tx_value != expected_base_units:
            raise ValueError(f"Transaction value mismatch. Expected {expected_base_units} wei, got {tx_value} wei.")

    # 16. Verify deadline
    if is_v3 or is_v2:
        event_deadline = int(event_args["deliveryDeadline"])
    else:
        event_deadline = int(event_args["deadline"])
    if event_deadline != deal.deadline_ts:
        raise ValueError(f"Deadline mismatch. Deal deadline is {deal.deadline_ts}, event has {event_deadline}.")

    # 17. Verify agreement hash strictly against expected deal agreement_hash
    raw_event_hash = event_args["agreementHash"]
    event_hash_hex = ("0x" + raw_event_hash.hex()) if isinstance(raw_event_hash, (bytes, bytearray)) else str(raw_event_hash)

    if is_v3:
        eff_fee_bps = int(deal.fee_bps) if deal.fee_bps is not None else resolve_v3_platform_fee_bps(settings)
        eff_treasury = (
            Web3.to_checksum_address(deal.treasury_address)
            if deal.treasury_address
            else resolve_v3_treasury_address(effective_chain_id, settings)
        )
        # Re-calculate authoritative V3 canonical agreement hash from database records
        expected_hash = agreement_service.hash_v3_agreement_terms(
            deal_id=str(deal.id),
            agreement_version=deal.agreement_version or 1,
            previous_agreement_hash=deal.previous_agreement_hash or ("0x" + "0" * 64),
            offer_id=str(deal.offer_id),
            buyer_address=buyer_wallet,
            seller_address=event_seller,
            token_address=deal.token_address or ETH_SENTINEL_ADDRESS,
            amount_base_units=int(deal.amount_base_units),
            fee_bps=eff_fee_bps,
            treasury_address=eff_treasury,
            delivery_deadline=int(deal.deadline_ts),
        ).lower()
        if deal.agreement_hash and deal.agreement_hash.lower() != expected_hash:
            raise ValueError("Deal record agreement hash does not match authoritative canonical agreement hash.")
    else:
        # Re-calculate authoritative canonical agreement hash from database records (Phase 5D.2)
        from sqlalchemy.orm import selectinload
        stmt_offer = (
            select(Offer)
            .where(Offer.id == deal.offer_id)
            .options(selectinload(Offer.requirement))
        )
        offer = (await db.execute(stmt_offer)).scalar_one_or_none()
        if offer and offer.requirement:
            _, canonical_hash = agreement_service.generate_canonical_hash_for_entities(
                offer, offer.requirement
            )
            expected_hash = canonical_hash.lower()
            if deal.agreement_hash and deal.agreement_hash.lower() != expected_hash:
                raise ValueError("Deal record agreement hash does not match authoritative canonical agreement hash.")
        elif deal.agreement_hash:
            expected_hash = deal.agreement_hash.lower()
        else:
            raise ValueError(
                "Deal does not have an expected agreement hash recorded in the database. "
                "Verification cannot proceed without an authoritative expected agreement hash."
            )

    if not expected_hash.startswith("0x"):
        expected_hash = "0x" + expected_hash
    if event_hash_hex.lower() != expected_hash:
        raise ValueError(f"Agreement hash mismatch. Expected {expected_hash}, got {event_hash_hex}.")

    # 17.5. Verify cryptographic consent from both buyer and seller (Phase 5D.3)
    from app.services import consent_service
    has_both_consents = await consent_service.check_both_parties_consented(
        db, deal.offer_id, expected_hash, deal_id=deal.id
    )
    if not has_both_consents:
        raise PermissionError(
            "Escrow funding cannot be verified: both buyer and seller must cryptographically "
            "sign and consent to the canonical agreement terms prior to funding."
        )

    # 18. Cross-check stored deal on the smart contract getter getDeal(dealId)
    try:
        on_chain_deal = contract.functions.getDeal(chain_deal_id).call()
    except Exception as exc:
        raise ValueError(f"Failed to read deal from contract getDeal(): {exc}")

    if is_v3:
        # V3 Struct: (dealUuidHash, buyer, seller, token, amount, feeBps, treasury, deadline, state, fundsWithdrawn, agreementHash)
        if len(on_chain_deal) != 11:
            raise ValueError(f"Expected 11-field tuple for V3 getDeal(), got {len(on_chain_deal)} fields.")
        (oc_uuid_hash, oc_buyer, oc_seller, oc_token, oc_amount, oc_fee_bps, oc_treasury, oc_deadline, oc_state, oc_withdrawn, oc_ag_hash) = on_chain_deal
        expected_uuid_hash = Web3.keccak(text=str(deal.id))
        if isinstance(oc_uuid_hash, (bytes, bytearray)):
            if oc_uuid_hash != expected_uuid_hash:
                raise ValueError("On-chain deal UUID hash does not match.")
        elif str(oc_uuid_hash).lower() != expected_uuid_hash.hex().lower():
            raise ValueError("On-chain deal UUID hash does not match.")

        if Web3.to_checksum_address(oc_buyer) != buyer_wallet:
            raise ValueError("On-chain deal buyer does not match.")
        if Web3.to_checksum_address(oc_seller) != event_seller:
            raise ValueError("On-chain deal seller does not match.")
        if Web3.to_checksum_address(oc_token) != expected_token:
            raise ValueError("On-chain deal token does not match.")
        if int(oc_amount) != expected_base_units:
            raise ValueError("On-chain deal amount does not match expected base units.")
        if deal.fee_bps is not None and int(oc_fee_bps) != deal.fee_bps:
            raise ValueError("On-chain deal feeBps does not match.")
        if deal.treasury_address is not None and Web3.to_checksum_address(oc_treasury) != Web3.to_checksum_address(deal.treasury_address):
            raise ValueError("On-chain deal treasury does not match.")
        if int(oc_deadline) != deal.deadline_ts:
            raise ValueError("On-chain deal deadline does not match.")
        if oc_state != 0:  # State.FUNDED
            raise ValueError(f"On-chain deal is not in FUNDED state (state={oc_state}).")
        if oc_withdrawn is not False:
            raise ValueError("On-chain deal indicates funds already withdrawn.")

        raw_oc_hash = ("0x" + oc_ag_hash.hex()) if isinstance(oc_ag_hash, (bytes, bytearray)) else str(oc_ag_hash)
        if expected_hash.lower() != raw_oc_hash.lower():
            raise ValueError("On-chain deal agreement hash does not match.")

    elif is_v2:
        # V2 Struct: (buyer, seller, amount, deadline, agreementHash, dealUuidHash, state, fundsWithdrawn)
        (oc_buyer, oc_seller, oc_amount, oc_deadline, oc_ag_hash, oc_uuid_hash, oc_state, oc_withdrawn) = on_chain_deal
        expected_uuid_hash = Web3.keccak(text=str(deal.id))
        if isinstance(oc_uuid_hash, (bytes, bytearray)):
            if oc_uuid_hash != expected_uuid_hash:
                raise ValueError("On-chain deal UUID hash does not match.")
        elif str(oc_uuid_hash).lower() != expected_uuid_hash.hex().lower():
            raise ValueError("On-chain deal UUID hash does not match.")

        if Web3.to_checksum_address(oc_buyer) != buyer_wallet:
            raise ValueError("On-chain deal buyer does not match.")
        if Web3.to_checksum_address(oc_seller) != event_seller:
            raise ValueError("On-chain deal seller does not match.")
        if int(oc_amount) != expected_base_units:
            raise ValueError("On-chain deal amount does not match expected wei.")
        if int(oc_deadline) != deal.deadline_ts:
            raise ValueError("On-chain deal deadline does not match.")
        if oc_state != 0:  # State.FUNDED
            raise ValueError(f"On-chain deal is not in FUNDED state (state={oc_state}).")
        if oc_withdrawn is not False:
            raise ValueError("On-chain deal indicates funds already withdrawn.")
    else:
        # V1 Struct: (buyer, seller, amount, deadline, agreementHash, state, fundsWithdrawn)
        (oc_buyer, oc_seller, oc_amount, oc_deadline, oc_ag_hash, oc_state, oc_withdrawn) = on_chain_deal
        if Web3.to_checksum_address(oc_buyer) != buyer_wallet:
            raise ValueError("On-chain deal buyer does not match.")
        if Web3.to_checksum_address(oc_seller) != event_seller:
            raise ValueError("On-chain deal seller does not match.")
        if int(oc_amount) != expected_base_units:
            raise ValueError("On-chain deal amount does not match expected wei.")
        if int(oc_deadline) != deal.deadline_ts:
            raise ValueError("On-chain deal deadline does not match.")
        if oc_state != 0:  # State.FUNDED
            raise ValueError(f"On-chain deal is not in FUNDED state (state={oc_state}).")
        if oc_withdrawn is not False:
            raise ValueError("On-chain deal indicates funds already withdrawn.")

    # 19. All checks passed — commit changes atomically with race-condition guard
    deal.chain_deal_id = chain_deal_id
    deal.fund_tx_hash = clean_tx_hash
    deal.on_chain_state = EscrowState.FUNDED
    deal.contract_address = contract_address
    deal.contract_version = contract_version

    try:
        await db.commit()
        await db.refresh(deal)
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Database integrity conflict: the transaction hash or on-chain deal ID is already associated with another deal."
        ) from exc

    logger.info("Successfully verified and marked deal %s as FUNDED (chain_deal_id=%s)", deal.id, chain_deal_id)
    return deal


STATE_INT_TO_ENUM: dict[int, EscrowState] = {
    0: EscrowState.FUNDED,
    1: EscrowState.CONFIRMED,
    2: EscrowState.RELEASED,
    3: EscrowState.REFUNDED,
    4: EscrowState.CANCELLED,
    5: EscrowState.DISPUTED,
    6: EscrowState.RESOLVED,
}

TERMINAL_STATES = {
    EscrowState.RELEASED,
    EscrowState.REFUNDED,
    EscrowState.CANCELLED,
    EscrowState.RESOLVED,
}


async def sync_deal_state(
    db: AsyncSession,
    deal_id: uuid.UUID,
    caller: User,
) -> EscrowDeal:
    """
    Synchronize cached deal state with on-chain smart contract (V1 or V2).

    Security and architectural rules enforced:
      1. Deal must exist and caller must be authorized (buyer or seller).
      2. Deal must be linked to an on-chain deal ID.
      3. Contract identity is resolved from trusted persisted metadata.
      4. For legacy records lacking contract metadata, inspects fund_tx_hash on-chain,
         validates the destination against configured V1/V2 addresses, and persists it.
      5. Strictly validates contract address and version: never silently falls back.
      6. Selects get_escrow_contract for V1 (7-tuple) or get_escrow_v2_contract for V2 (8-tuple).
      7. Validates on-chain dealUuidHash (for V2), buyer, seller, amount, and agreement hash.
      8. Protects terminal states from being downgraded.
    """
    from sqlalchemy.orm import selectinload

    stmt = (
        select(EscrowDeal)
        .where(EscrowDeal.id == deal_id)
        .options(
            selectinload(EscrowDeal.offer).selectinload(Offer.requirement),
            selectinload(EscrowDeal.buyer),
            selectinload(EscrowDeal.seller),
        )
    )
    deal = (await db.execute(stmt)).scalar_one_or_none()
    if deal is None:
        raise ValueError("Deal not found.")

    if deal.buyer_id != caller.id and deal.seller_id != caller.id:
        raise PermissionError("Access denied.")

    if deal.chain_deal_id is None:
        raise ValueError("Deal is not linked to an on-chain deal ID.")

    settings = get_settings()
    resolved_offer = await _load_deal_offer_for_chain_resolution(db, deal)
    effective_chain_id = _resolve_deal_chain_id(deal, settings, offer=resolved_offer)
    w3 = _get_web3_for_chain(effective_chain_id, settings)
    try:
        connected = bool(w3.is_connected())
    except Exception as exc:
        raise ValueError(f"Unable to connect to blockchain RPC node: {scrub_rpc_secrets(str(exc))}") from exc
    if not connected:
        raise ValueError("Unable to connect to blockchain RPC node.")

    try:
        current_chain_id = w3.eth.chain_id
    except Exception as exc:
        raise ValueError(f"Failed to query chain ID from RPC: {scrub_rpc_secrets(str(exc))}") from exc

    if current_chain_id != effective_chain_id:
        raise ValueError(f"Chain ID mismatch. Expected {effective_chain_id}, got {current_chain_id}.")

    v1_address = resolve_v1_contract_address(effective_chain_id, settings)
    v2_address = resolve_v2_contract_address(effective_chain_id, settings)
    v3_address = _resolve_v3_address_strict(
        effective_chain_id,
        allow_unconfigured_local=(effective_chain_id == CHAIN_ID_ANVIL and deal.contract_version != "v3"),
    )

    contract_version = deal.contract_version
    contract_address = Web3.to_checksum_address(deal.contract_address) if deal.contract_address else None

    # Safe backward-compatibility resolution for legacy records without contract metadata
    if not contract_version or not contract_address:
        if deal.fund_tx_hash:
            try:
                tx = w3.eth.get_transaction(deal.fund_tx_hash)
            except Exception as exc:
                raise ValueError(f"Failed to query historical funding transaction: {scrub_rpc_secrets(str(exc))}") from exc
            if not tx:
                raise ValueError("Historical funding transaction not found on chain.")
            tx_to = tx.get("to") if isinstance(tx, dict) or hasattr(tx, "get") else getattr(tx, "to", None)
            if not tx_to:
                raise ValueError("Historical transaction has no destination address.")
            tx_to_checksum = Web3.to_checksum_address(tx_to)
            if v3_address and tx_to_checksum == v3_address:
                contract_version = "v3"
                contract_address = v3_address
            elif v2_address and tx_to_checksum == v2_address:
                contract_version = "v2"
                contract_address = v2_address
            elif v1_address and tx_to_checksum == v1_address:
                contract_version = "v1"
                contract_address = v1_address
            else:
                raise ValueError(
                    f"Historical transaction destination ({tx_to_checksum}) does not match any configured contract address."
                )
            deal.contract_address = contract_address
            deal.contract_version = contract_version
            await db.commit()
            await db.refresh(deal)
        else:
            raise ValueError("Deal has missing contract metadata and no fund_tx_hash for resolution.")

    # Strict contract identity validation
    if contract_version == "v3":
        if not v3_address:
            raise ValueError("V3 escrow contract is not configured in backend settings.")
        if contract_address != v3_address:
            raise ValueError(f"Persisted contract address ({contract_address}) does not match configured V3 address ({v3_address}).")
        contract = get_escrow_v3_contract(w3, contract_address, chain_id=effective_chain_id)
        if contract is None:
            raise ValueError("V3 escrow contract could not be loaded or ABI artifact is missing.")
    elif contract_version == "v2":
        if not v2_address:
            raise ValueError("V2 escrow contract is not configured in backend settings.")
        if contract_address != v2_address:
            raise ValueError(f"Persisted contract address ({contract_address}) does not match configured V2 address ({v2_address}).")
        contract = get_escrow_v2_contract(w3, chain_id=effective_chain_id)
        if contract is None:
            raise ValueError("V2 escrow contract could not be loaded or ABI artifact is missing.")
    elif contract_version == "v1":
        if not v1_address:
            raise ValueError("V1 escrow contract is not configured in backend settings.")
        if contract_address != v1_address:
            raise ValueError(f"Persisted contract address ({contract_address}) does not match configured V1 address ({v1_address}).")
        contract = get_escrow_contract(w3, chain_id=effective_chain_id)
        if contract is None:
            raise ValueError("V1 escrow contract could not be loaded or ABI artifact is missing.")
    else:
        raise ValueError(f"Unsupported contract version '{contract_version}'.")

    # Read on-chain deal state
    try:
        on_chain_raw = contract.functions.getDeal(deal.chain_deal_id).call()
    except Exception as exc:
        raise ValueError(f"Failed to read deal from contract getDeal(): {scrub_rpc_secrets(str(exc))}") from exc

    if contract_version == "v3":
        # V3 Deal struct: (dealUuidHash, buyer, seller, token, amount, feeBps, treasury, deadline, state, fundsWithdrawn, agreementHash)
        if len(on_chain_raw) != 11:
            raise ValueError(f"Expected 11-field tuple for V3 getDeal(), got {len(on_chain_raw)} fields.")
        (oc_uuid_hash, oc_buyer, oc_seller, oc_token, oc_amount, oc_fee_bps, oc_treasury, oc_deadline, oc_state, oc_withdrawn, oc_ag_hash) = on_chain_raw
        expected_uuid_hash = Web3.keccak(text=str(deal.id))
        if isinstance(oc_uuid_hash, (bytes, bytearray)):
            if oc_uuid_hash != expected_uuid_hash:
                raise ValueError("On-chain deal UUID hash does not match.")
        elif str(oc_uuid_hash).lower() != expected_uuid_hash.hex().lower():
            raise ValueError("On-chain deal UUID hash does not match.")
    elif contract_version == "v2":
        # V2 Deal struct: (buyer, seller, amount, deadline, agreementHash, dealUuidHash, state, fundsWithdrawn)
        if len(on_chain_raw) != 8:
            raise ValueError(f"Expected 8-field tuple for V2 getDeal(), got {len(on_chain_raw)} fields.")
        (oc_buyer, oc_seller, oc_amount, oc_deadline, oc_ag_hash, oc_uuid_hash, oc_state, oc_withdrawn) = on_chain_raw
        expected_uuid_hash = Web3.keccak(text=str(deal.id))
        if isinstance(oc_uuid_hash, (bytes, bytearray)):
            if oc_uuid_hash != expected_uuid_hash:
                raise ValueError("On-chain deal UUID hash does not match.")
        elif str(oc_uuid_hash).lower() != expected_uuid_hash.hex().lower():
            raise ValueError("On-chain deal UUID hash does not match.")
    else:
        # V1 Deal struct: (buyer, seller, amount, deadline, agreementHash, state, fundsWithdrawn)
        if len(on_chain_raw) != 7:
            raise ValueError(f"Expected 7-field tuple for V1 getDeal(), got {len(on_chain_raw)} fields.")
        (oc_buyer, oc_seller, oc_amount, oc_deadline, oc_ag_hash, oc_state, oc_withdrawn) = on_chain_raw

    # 1. Validate on-chain buyer against database record if buyer wallet is registered
    if deal.buyer and deal.buyer.wallet_address:
        if Web3.to_checksum_address(oc_buyer) != Web3.to_checksum_address(deal.buyer.wallet_address):
            raise ValueError(f"On-chain buyer ({oc_buyer}) does not match deal buyer ({deal.buyer.wallet_address}).")

    # 2. Validate on-chain seller against database record if seller wallet is registered
    if deal.seller and deal.seller.wallet_address:
        if Web3.to_checksum_address(oc_seller) != Web3.to_checksum_address(deal.seller.wallet_address):
            raise ValueError(f"On-chain seller ({oc_seller}) does not match deal seller ({deal.seller.wallet_address}).")

    # 3. Validate on-chain amount against deal amount (exact base units)
    expected_amount = int(deal.amount_base_units) if deal.amount_base_units else int(Decimal(str(deal.amount_eth)) * Decimal(10**18))
    if int(oc_amount) != expected_amount:
        raise ValueError(f"On-chain amount ({oc_amount}) does not match expected amount ({expected_amount}).")

    # 4. Validate agreement hash if present
    if deal.agreement_hash:
        raw_ag_hash = ("0x" + oc_ag_hash.hex()) if isinstance(oc_ag_hash, (bytes, bytearray)) else str(oc_ag_hash)
        expected_hash = deal.agreement_hash.lower()
        if not expected_hash.startswith("0x"):
            expected_hash = "0x" + expected_hash
        if raw_ag_hash.lower() != expected_hash:
            raise ValueError(f"On-chain agreement hash ({raw_ag_hash}) does not match expected ({expected_hash}).")

    # 5. Map Solidity integer state to EscrowState enum
    if oc_state not in STATE_INT_TO_ENUM:
        raise ValueError(f"Unknown on-chain state integer: {oc_state}")

    new_state = STATE_INT_TO_ENUM[oc_state]

    # 6. Terminal state protection: terminal states cannot be downgraded
    if deal.on_chain_state in TERMINAL_STATES and new_state not in TERMINAL_STATES:
        logger.warning(
            "Sync rejected: attempt to overwrite terminal state %s with %s for deal %s",
            deal.on_chain_state, new_state, deal.id
        )
        return deal

    if deal.on_chain_state != new_state:
        deal.on_chain_state = new_state
        await db.commit()
        await db.refresh(deal)

    return deal


def get_contract_info() -> dict:
    """Return publicly safe, chain-separated contract metadata for the frontend."""
    settings = get_settings()
    resolved_chain_id = int(settings.chain_id)
    if resolved_chain_id not in SUPPORTED_CHAIN_IDS:
        raise UnsupportedChainError(f"Unsupported chain_id: {resolved_chain_id}")

    abi = _load_abi()
    v3_abi = None
    try:
        v3_abi = load_v3_contract_abi()
    except Exception:
        pass

    v1_address = resolve_v1_contract_address(resolved_chain_id, settings)
    v2_address = resolve_v2_contract_address(resolved_chain_id, settings)
    v3_address = _resolve_v3_address_strict(
        resolved_chain_id,
        allow_unconfigured_local=(resolved_chain_id == CHAIN_ID_ANVIL),
    )
    safe_rpc_url = sanitize_rpc_url(resolve_rpc_url_for_chain(resolved_chain_id, settings))

    return {
        "address": v1_address,
        "v2_address": v2_address,
        "v3_address": v3_address,
        "rpc_url": safe_rpc_url,
        "chain_id": resolved_chain_id,
        "abi": abi,
        "v3_abi": v3_abi,
        "configured": bool((v1_address or v2_address or v3_address) and (abi or v3_abi)),
    }


def get_tokens_for_chain(chain_id: Optional[int] = None) -> dict:
    """
    Return authoritative, chain-scoped token registry metadata for the requested
    or configured chain_id. Fails closed on unsupported chains or missing/invalid
    registry or V3 configuration, and scrubs secrets from diagnostic strings.
    """
    settings = get_settings()
    raw_chain_id = chain_id if chain_id is not None else getattr(settings, "chain_id", None)
    if raw_chain_id is None or isinstance(raw_chain_id, bool):
        raise UnsupportedChainError("Chain ID is not configured or invalid.")
    try:
        resolved_chain_id = int(raw_chain_id)
    except (TypeError, ValueError) as exc:
        raise UnsupportedChainError(f"Invalid chain_id: {raw_chain_id!r}") from exc

    if resolved_chain_id not in SUPPORTED_CHAIN_IDS:
        raise UnsupportedChainError(
            f"Unsupported chain_id: {resolved_chain_id}. Supported chains: {sorted(list(SUPPORTED_CHAIN_IDS))}"
        )

    registry = get_token_registry()

    if resolved_chain_id == CHAIN_ID_ANVIL:
        raw_anvil_v3 = getattr(registry.settings, "escrow_v3_contract_address", None) or getattr(
            registry.settings, "anvil_escrow_v3_contract_address", None
        )
        has_explicit_v3 = bool(raw_anvil_v3 and str(raw_anvil_v3).strip())
        v3_address = _resolve_v3_address_strict(
            resolved_chain_id,
            allow_unconfigured_local=(not has_explicit_v3),
        )
    else:
        v3_address = _resolve_v3_address_strict(
            resolved_chain_id,
            allow_unconfigured_local=False,
        )

    tokens = registry.get_all_tokens(resolved_chain_id)
    if not tokens:
        raise TokenConfigurationError(
            f"Token registry has no configured tokens for chain_id {resolved_chain_id}."
        )
    registry.validate_chain_tokens(tokens, resolved_chain_id)

    ttl_seconds = getattr(registry.settings, "token_verification_ttl_seconds", None)
    if v3_address is not None:
        tokens = registry.verify_chain_tokens_if_needed(
            resolved_chain_id,
            v3_escrow_address=v3_address,
            ttl_seconds=ttl_seconds,
        )

    serialized_tokens: list[dict[str, Any]] = []
    for meta in tokens:
        is_native = meta.token_type == TokenType.NATIVE
        token_type_str = meta.token_type.value if hasattr(meta.token_type, "value") else str(meta.token_type)
        trust_level_str = meta.trust_level.value if hasattr(meta.trust_level, "value") else str(meta.trust_level)
        op_permitted = (
            bool(meta.operator_funding_permitted)
            if meta.operator_funding_permitted is not None
            else bool(meta.is_funding_permitted)
        )
        failure_reason = (
            scrub_rpc_secrets(meta.verification_failure_reason)
            if meta.verification_failure_reason
            else None
        )
        serialized_tokens.append(
            {
                "chain_id": resolved_chain_id,
                "token_address": (
                    ETH_SENTINEL_ADDRESS
                    if is_native
                    else Web3.to_checksum_address(meta.token_address)
                ),
                "symbol": meta.symbol,
                "name": meta.name,
                "decimals": int(meta.decimals),
                "token_type": token_type_str,
                "is_native": is_native,
                "is_enabled": bool(meta.is_enabled),
                "operator_funding_permitted": op_permitted,
                "on_chain_allowed": bool(meta.on_chain_allowed),
                "is_funding_permitted": bool(meta.is_funding_permitted),
                "can_fund": bool(meta.can_fund(ttl_seconds=ttl_seconds)),
                "trust_level": trust_level_str,
                "verification_failure_reason": failure_reason,
                "verified_at": meta.verified_at,
            }
        )

    return {
        "chain_id": resolved_chain_id,
        "v3_contract_address": v3_address,
        "tokens": serialized_tokens,
    }
