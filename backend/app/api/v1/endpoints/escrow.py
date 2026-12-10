"""Escrow deal endpoints and on-chain funding verification."""
from __future__ import annotations

import logging
import uuid
from decimal import Decimal

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import Web3

from app.config import get_settings
from app.core.blockchain import get_escrow_contract, get_web3, scrub_rpc_secrets
from app.core.database import get_db
from app.core.numeric import UNIX_TIMESTAMP_MAX
from app.core.token_registry import TokenConfigurationError, TokenRegistryError, UnsupportedChainError
from app.models.models import EscrowDeal, EscrowState, Offer, OfferStatus, User
from app.schemas.escrow import (
    CanonicalAgreementResponse,
    EscrowDealCreate,
    EscrowDealRead,
    EscrowTokenListResponse,
    EscrowTransactionRead,
    PaginatedEscrowDeals,
    VerifyFundingRequest,
)
from app.schemas.consent import (
    AgreementAmendmentRead,
    AgreementLifecycleHistoryResponse,
    ConsentChallengeResponse,
    ConsentStatusResponse,
    ConsentVerifyRequest,
    ConsentVerifyResponse,
    ContractDeadlineExtensionPayloadResponse,
    ContractFundingPayloadResponse,
    ContractRegistrationPayloadResponse,
    DeadlineExtensionChallengeResponse,
    DeadlineExtensionRead,
    PartyConsentProofPayload,
    ProposeAmendmentRequest,
    ProposeDeadlineExtensionRequest,
)
from app.services.auth_deps import get_current_user
from app.services import agreement_service, consent_service, escrow_service, offer_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/escrow", tags=["escrow"])


@router.get("/contract-info", summary="Get deployed contract address and ABI")
async def contract_info(_: User = Depends(get_current_user)) -> dict:
    """
    Return the escrow contract address and ABI for the frontend wallet integration.
    The frontend uses this to construct fundDeal() call data for MetaMask.
    """
    return escrow_service.get_contract_info()


@router.get(
    "/tokens",
    response_model=EscrowTokenListResponse,
    summary="List chain-scoped V3 supported token registry metadata",
)
async def list_escrow_tokens(
    chain_id: Optional[int] = Query(
        None,
        description="Target EIP-155 chain ID (defaults to configured backend CHAIN_ID).",
    ),
    _: User = Depends(get_current_user),
) -> EscrowTokenListResponse:
    """
    Return authoritative, chain-scoped token registry metadata for the requested
    or configured blockchain network without exposing secrets or RPC URLs.
    """
    try:
        payload = await run_in_threadpool(escrow_service.get_tokens_for_chain, chain_id=chain_id)
        return EscrowTokenListResponse.model_validate(payload)
    except UnsupportedChainError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=scrub_rpc_secrets(str(exc)),
        ) from exc
    except (TokenConfigurationError, TokenRegistryError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=scrub_rpc_secrets(str(exc)),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=scrub_rpc_secrets(str(exc)),
        ) from exc


@router.post(
    "/deals",
    response_model=EscrowDealRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create an escrow deal record for an accepted offer",
)
async def create_deal(
    data: EscrowDealCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EscrowDealRead:
    # Verify the offer is accepted and the caller is the buyer
    offer = await offer_service.get_offer(db, data.offer_id)
    if offer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Offer not found.")
    if offer.status != OfferStatus.ACCEPTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only accepted offers can initiate an escrow deal.",
        )
    from app.services.requirement_service import get_requirement
    req = await get_requirement(db, offer.requirement_id)
    if req is None or req.buyer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the buyer of this requirement can initiate escrow.",
        )

    # Idempotency check: if an escrow deal already exists for this offer, return it
    stmt = select(EscrowDeal).where(EscrowDeal.offer_id == data.offer_id)
    existing_deal = (await db.execute(stmt)).scalar_one_or_none()
    if existing_deal is not None:
        if not existing_deal.agreement_hash:
            _, ag_hash = agreement_service.generate_canonical_hash_for_entities(offer, req)
            existing_deal.agreement_hash = ag_hash
            await db.commit()
            await db.refresh(existing_deal)
        return EscrowDealRead.model_validate(existing_deal)

    try:
        deal = await escrow_service.create_escrow_deal_record(
            db,
            buyer_id=current_user.id,
            seller_id=offer.seller_id,
            data=data,
            offer=offer,
            requirement=req,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return EscrowDealRead.model_validate(deal)


STATE_INT_TO_ENUM: dict[int, EscrowState] = {
    0: EscrowState.FUNDED,
    1: EscrowState.CONFIRMED,
    2: EscrowState.RELEASED,
    3: EscrowState.REFUNDED,
    4: EscrowState.CANCELLED,
    5: EscrowState.DISPUTED,
    6: EscrowState.RESOLVED,
}


def format_escrow_transaction(deal: EscrowDeal) -> EscrowTransactionRead:
    req_title = None
    req_category = None
    offer_terms = None
    if deal.offer:
        offer_terms = deal.offer.terms
        if deal.offer.requirement:
            req_title = deal.offer.requirement.title
            req_category = deal.offer.requirement.category

    buyer_name = deal.buyer.display_name if deal.buyer else None
    buyer_wallet = deal.buyer.wallet_address if deal.buyer else None
    seller_name = deal.seller.display_name if deal.seller else None
    seller_wallet = deal.seller.wallet_address if deal.seller else None

    raw_amount_base_units = getattr(deal, "amount_base_units", None)
    if raw_amount_base_units is not None and not isinstance(raw_amount_base_units, str):
        if isinstance(raw_amount_base_units, (float, bool)):
            raise ValueError("Escrow deal amount_base_units cannot be a float or bool.")
        raw_amount_base_units = str(raw_amount_base_units)

    return EscrowTransactionRead(
        id=deal.id,
        offer_id=deal.offer_id,
        buyer_id=deal.buyer_id,
        seller_id=deal.seller_id,
        chain_deal_id=deal.chain_deal_id,
        fund_tx_hash=deal.fund_tx_hash,
        amount_eth=float(deal.amount_eth),
        chain_id=getattr(deal, "chain_id", None),
        token_address=getattr(deal, "token_address", None),
        token_symbol=getattr(deal, "token_symbol", None),
        token_decimals=getattr(deal, "token_decimals", None),
        amount_base_units=raw_amount_base_units,
        fee_bps=getattr(deal, "fee_bps", None),
        treasury_address=getattr(deal, "treasury_address", None),
        agreement_version=getattr(deal, "agreement_version", None),
        previous_agreement_hash=getattr(deal, "previous_agreement_hash", None),
        deadline_ts=deal.deadline_ts,
        agreement_hash=deal.agreement_hash,
        on_chain_state=deal.on_chain_state,
        contract_address=deal.contract_address,
        contract_version=deal.contract_version,
        created_at=deal.created_at,
        updated_at=deal.updated_at,
        requirement_title=req_title,
        requirement_category=req_category,
        offer_terms=offer_terms,
        buyer_display_name=buyer_name,
        buyer_wallet_address=buyer_wallet,
        seller_display_name=seller_name,
        seller_wallet_address=seller_wallet,
    )


@router.get(
    "/deals/buyer",
    response_model=PaginatedEscrowDeals,
    summary="List escrow deals for the authenticated buyer",
)
async def list_buyer_deals(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    deal_state: EscrowState | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedEscrowDeals:
    """Return paginated list of escrow transactions where current user is the buyer."""
    query = (
        select(EscrowDeal)
        .where(EscrowDeal.buyer_id == current_user.id)
        .options(
            selectinload(EscrowDeal.offer).selectinload(Offer.requirement),
            selectinload(EscrowDeal.buyer),
            selectinload(EscrowDeal.seller),
        )
        .order_by(EscrowDeal.created_at.desc())
    )
    if deal_state is not None:
        query = query.where(EscrowDeal.on_chain_state == deal_state)

    count_query = select(func.count()).select_from(EscrowDeal).where(EscrowDeal.buyer_id == current_user.id)
    if deal_state is not None:
        count_query = count_query.where(EscrowDeal.on_chain_state == deal_state)
    total = (await db.execute(count_query)).scalar_one()

    items_query = query.offset((page - 1) * page_size).limit(page_size)
    deals = (await db.execute(items_query)).scalars().all()

    return PaginatedEscrowDeals(
        items=[format_escrow_transaction(d) for d in deals],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/deals/seller",
    response_model=PaginatedEscrowDeals,
    summary="List escrow deals for the authenticated seller",
)
async def list_seller_deals(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    deal_state: EscrowState | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedEscrowDeals:
    """Return paginated list of escrow transactions where current user is the seller."""
    query = (
        select(EscrowDeal)
        .where(EscrowDeal.seller_id == current_user.id)
        .options(
            selectinload(EscrowDeal.offer).selectinload(Offer.requirement),
            selectinload(EscrowDeal.buyer),
            selectinload(EscrowDeal.seller),
        )
        .order_by(EscrowDeal.created_at.desc())
    )
    if deal_state is not None:
        query = query.where(EscrowDeal.on_chain_state == deal_state)

    count_query = select(func.count()).select_from(EscrowDeal).where(EscrowDeal.seller_id == current_user.id)
    if deal_state is not None:
        count_query = count_query.where(EscrowDeal.on_chain_state == deal_state)
    total = (await db.execute(count_query)).scalar_one()

    items_query = query.offset((page - 1) * page_size).limit(page_size)
    deals = (await db.execute(items_query)).scalars().all()

    return PaginatedEscrowDeals(
        items=[format_escrow_transaction(d) for d in deals],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/deals/{deal_id}/sync",
    response_model=EscrowTransactionRead,
    summary="Synchronize cached deal state with on-chain smart contract",
)
async def sync_deal_state(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EscrowTransactionRead:
    """Read the latest on-chain state from getDeal() and update cached on_chain_state."""
    try:
        deal = await escrow_service.sync_deal_state(
            db=db,
            deal_id=deal_id,
            caller=current_user,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        msg = str(exc)
        if "not found" in msg.lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=msg)

    return format_escrow_transaction(deal)


@router.get(
    "/deals/by-offer/{offer_id}",
    response_model=EscrowDealRead,
    summary="Get escrow deal record by offer ID",
)
async def get_deal_by_offer(
    offer_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EscrowDealRead:
    stmt = select(EscrowDeal).where(EscrowDeal.offer_id == offer_id)
    deal = (await db.execute(stmt)).scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Escrow deal not found for this offer.")
    if deal.buyer_id != current_user.id and deal.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    return EscrowDealRead.model_validate(deal)


@router.post(
    "/deals/{deal_id}/verify-funding",
    response_model=EscrowDealRead,
    summary="Verify on-chain funding transaction for an escrow deal",
)
async def verify_funding(
    deal_id: uuid.UUID,
    data: VerifyFundingRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EscrowDealRead:
    """
    Independently verify an on-chain fundDeal transaction receipt and event logs.
    Only the buyer can verify funding for their deal.
    """
    result = await db.execute(
        select(EscrowDeal)
        .where(EscrowDeal.id == deal_id)
        .options(selectinload(EscrowDeal.offer))
    )
    deal = result.scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found.")

    if deal.buyer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the buyer can verify funding for this deal.",
        )

    try:
        updated_deal = await escrow_service.verify_funding_transaction(
            db=db,
            deal=deal,
            tx_hash=data.tx_hash,
            buyer=current_user,
        )
    except escrow_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return EscrowDealRead.model_validate(updated_deal)


@router.get("/{deal_id}", response_model=EscrowTransactionRead, summary="Get escrow deal details")
async def get_deal(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EscrowTransactionRead:
    stmt = (
        select(EscrowDeal)
        .where(EscrowDeal.id == deal_id)
        .options(
            selectinload(EscrowDeal.offer).selectinload(Offer.requirement),
            selectinload(EscrowDeal.buyer),
            selectinload(EscrowDeal.seller),
        )
    )
    result = await db.execute(stmt)
    deal = result.scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found.")
    if deal.buyer_id != current_user.id and deal.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    return format_escrow_transaction(deal)


@router.get(
    "/deals/{deal_id}/agreement",
    response_model=CanonicalAgreementResponse,
    summary="Get authoritative canonical agreement and hash for an escrow deal",
)
async def get_deal_agreement(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CanonicalAgreementResponse:
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found.")
    if deal.buyer_id != current_user.id and deal.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    try:
        canonical_dict, ag_hash = await agreement_service.get_canonical_agreement_for_offer(db, deal.offer_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return CanonicalAgreementResponse(
        deal_id=deal.id,
        offer_id=deal.offer_id,
        agreement_hash=ag_hash,
        canonical_agreement=canonical_dict,
        schema_version=agreement_service.CANONICAL_AGREEMENT_SCHEMA_VERSION,
    )


@router.get(
    "/offers/{offer_id}/agreement",
    response_model=CanonicalAgreementResponse,
    summary="Get authoritative canonical agreement and hash for an accepted offer",
)
async def get_offer_agreement(
    offer_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CanonicalAgreementResponse:
    stmt = (
        select(Offer)
        .where(Offer.id == offer_id)
        .options(selectinload(Offer.requirement))
    )
    offer = (await db.execute(stmt)).scalar_one_or_none()
    if offer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Offer not found.")
    if offer.requirement is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requirement not found.")
    if offer.requirement.buyer_id != current_user.id and offer.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    try:
        canonical_dict, ag_hash = await agreement_service.get_canonical_agreement_for_offer(db, offer.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    deal_stmt = select(EscrowDeal).where(EscrowDeal.offer_id == offer.id)
    deal = (await db.execute(deal_stmt)).scalar_one_or_none()

    return CanonicalAgreementResponse(
        deal_id=deal.id if deal else None,
        offer_id=offer.id,
        agreement_hash=ag_hash,
        canonical_agreement=canonical_dict,
        schema_version=agreement_service.CANONICAL_AGREEMENT_SCHEMA_VERSION,
    )


# ---------------------------------------------------------------------------
# Cryptographic Agreement Consent Endpoints (Phase 5D.3: EIP-712)
# ---------------------------------------------------------------------------

@router.get(
    "/offers/{offer_id}/consent",
    response_model=ConsentStatusResponse,
    summary="Get cryptographic consent status for an offer agreement",
)
async def get_offer_consent_status(
    offer_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentStatusResponse:
    stmt = (
        select(Offer)
        .where(Offer.id == offer_id)
        .options(selectinload(Offer.requirement))
    )
    offer = (await db.execute(stmt)).scalar_one_or_none()
    if offer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Offer not found.")
    if offer.requirement is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requirement not found.")
    if offer.requirement.buyer_id != current_user.id and offer.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    try:
        return await consent_service.get_consent_status(db, offer_id)
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/deals/{deal_id}/consent",
    response_model=ConsentStatusResponse,
    summary="Get cryptographic consent status for an escrow deal agreement",
)
async def get_deal_consent_status(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentStatusResponse:
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found.")
    if deal.buyer_id != current_user.id and deal.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    try:
        return await consent_service.get_consent_status(db, deal.offer_id, deal_id=deal.id)
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/offers/{offer_id}/consent/challenge",
    response_model=ConsentChallengeResponse,
    summary="Request an EIP-712 agreement consent challenge for an offer",
)
async def request_offer_consent_challenge(
    offer_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentChallengeResponse:
    try:
        return await consent_service.create_consent_challenge(
            db, user=current_user, offer_id=offer_id
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/consent/challenge",
    response_model=ConsentChallengeResponse,
    summary="Request an EIP-712 agreement consent challenge for an escrow deal",
)
async def request_deal_consent_challenge(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentChallengeResponse:
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found.")
    if deal.buyer_id != current_user.id and deal.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    try:
        return await consent_service.create_consent_challenge(
            db, user=current_user, offer_id=deal.offer_id, deal_id=deal.id
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/offers/{offer_id}/consent/verify",
    response_model=ConsentVerifyResponse,
    summary="Submit signed EIP-712 challenge to record agreement consent for an offer",
)
async def verify_offer_consent(
    offer_id: uuid.UUID,
    data: ConsentVerifyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentVerifyResponse:
    try:
        return await consent_service.verify_and_record_consent(
            db=db,
            user=current_user,
            offer_id=offer_id,
            nonce=data.nonce,
            signature=data.signature,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/consent/verify",
    response_model=ConsentVerifyResponse,
    summary="Submit signed EIP-712 challenge to record agreement consent for a deal",
)
async def verify_deal_consent(
    deal_id: uuid.UUID,
    data: ConsentVerifyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentVerifyResponse:
    deal = (await db.execute(select(EscrowDeal).where(EscrowDeal.id == deal_id))).scalar_one_or_none()
    if deal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found.")
    if deal.buyer_id != current_user.id and deal.seller_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    try:
        return await consent_service.verify_and_record_consent(
            db=db,
            user=current_user,
            offer_id=deal.offer_id,
            nonce=data.nonce,
            signature=data.signature,
            deal_id=deal.id,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/deals/{deal_id}/contract-payload",
    response_model=ContractFundingPayloadResponse,
    summary="Get verified dual-consent contract funding payload for fundDealWithConsent",
)
async def get_contract_funding_payload(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ContractFundingPayloadResponse:
    """
    Retrieve authoritative, contract-ready payload for CipherTradeEscrowV2.fundDealWithConsent.
    Enforces all 15 verification steps. Read-only: does not consume nonces or mutate state.
    """
    try:
        return await consent_service.get_contract_funding_payload(
            db=db,
            deal_id=deal_id,
            caller=current_user,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


# ─────────────────────────────────────────────────────────────────────────────
# Phase 6.2.2.3.7: Pre-Funding Agreement Amendment & Deadline Extension Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/deals/{deal_id}/amendments/propose",
    response_model=AgreementAmendmentRead,
    status_code=status.HTTP_201_CREATED,
    summary="Propose a pre-funding agreement amendment (v2..vN)",
)
async def propose_amendment(
    deal_id: uuid.UUID,
    data: ProposeAmendmentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AgreementAmendmentRead:
    try:
        amendment = await consent_service.propose_or_create_amendment(
            db=db,
            user=current_user,
            deal_id=deal_id,
            token_address=data.token_address,
            currency=data.currency,
            token_decimals=data.token_decimals,
            amount=data.amount,
            amount_base_units=data.amount_base_units,
            delivery_deadline=data.delivery_deadline,
        )
        await db.commit()
        await db.refresh(amendment)
        return AgreementAmendmentRead.model_validate(amendment)
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/amendments/{version}/challenge",
    response_model=ConsentChallengeResponse,
    summary="Request EIP-712 challenge for a proposed agreement amendment",
)
async def request_amendment_challenge(
    deal_id: uuid.UUID,
    version: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentChallengeResponse:
    try:
        return await consent_service.create_amendment_consent_challenge(
            db=db,
            user=current_user,
            deal_id=deal_id,
            agreement_version=version,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/amendments/{version}/verify",
    response_model=ConsentVerifyResponse,
    summary="Submit signed EIP-712 challenge for an agreement amendment",
)
async def verify_amendment_consent(
    deal_id: uuid.UUID,
    version: int,
    data: ConsentVerifyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentVerifyResponse:
    try:
        return await consent_service.verify_and_record_amendment_consent(
            db=db,
            user=current_user,
            deal_id=deal_id,
            agreement_version=version,
            nonce=data.nonce,
            signature=data.signature,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/deals/{deal_id}/amendments/{version}/contract-payload",
    response_model=ContractRegistrationPayloadResponse,
    summary="Get verified contract-ready payload for registerAgreementAmendment",
)
async def get_amendment_registration_payload(
    deal_id: uuid.UUID,
    version: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ContractRegistrationPayloadResponse:
    try:
        return await consent_service.get_amendment_registration_payload(
            db=db,
            user=current_user,
            deal_id=deal_id,
            agreement_version=version,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/amendments/{version}/confirm",
    response_model=AgreementAmendmentRead,
    summary="Confirm on-chain registration of agreement amendment",
)
async def confirm_amendment_registration(
    deal_id: uuid.UUID,
    version: int,
    tx_hash: str = Query(..., description="On-chain registration transaction hash"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AgreementAmendmentRead:
    try:
        amendment = await consent_service.confirm_amendment_registered(
            db=db,
            user=current_user,
            deal_id=deal_id,
            agreement_version=version,
            tx_hash=tx_hash,
        )
        return AgreementAmendmentRead.model_validate(amendment)
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/deadline-extension/challenge",
    response_model=DeadlineExtensionChallengeResponse,
    summary="Request EIP-712 challenge for post-funding deadline extension",
)
async def request_deadline_extension_challenge(
    deal_id: uuid.UUID,
    data: ProposeDeadlineExtensionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DeadlineExtensionChallengeResponse:
    try:
        return await consent_service.create_deadline_extension_challenge(
            db=db,
            user=current_user,
            deal_id=deal_id,
            new_deadline=data.new_deadline,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/deadline-extension/verify",
    response_model=ConsentVerifyResponse,
    summary="Submit signed EIP-712 challenge for post-funding deadline extension",
)
async def verify_deadline_extension_consent(
    deal_id: uuid.UUID,
    data: ConsentVerifyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConsentVerifyResponse:
    try:
        return await consent_service.verify_and_record_extension_consent(
            db=db,
            user=current_user,
            deal_id=deal_id,
            nonce=data.nonce,
            signature=data.signature,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/deals/{deal_id}/deadline-extension/contract-payload",
    response_model=ContractDeadlineExtensionPayloadResponse,
    summary="Get verified contract-ready payload for extendDeliveryDeadline",
)
async def get_deadline_extension_payload(
    deal_id: uuid.UUID,
    new_deadline: int = Query(..., gt=0, le=UNIX_TIMESTAMP_MAX, description="Target new deadline timestamp"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ContractDeadlineExtensionPayloadResponse:
    try:
        return await consent_service.get_deadline_extension_payload(
            db=db,
            user=current_user,
            deal_id=deal_id,
            new_deadline=new_deadline,
        )
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/deals/{deal_id}/deadline-extension/confirm",
    response_model=DeadlineExtensionRead,
    summary="Confirm on-chain execution of deadline extension",
)
async def confirm_deadline_extension(
    deal_id: uuid.UUID,
    new_deadline: int = Query(..., gt=0, le=UNIX_TIMESTAMP_MAX, description="Executed new deadline timestamp"),
    tx_hash: str = Query(..., description="On-chain extension transaction hash"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DeadlineExtensionRead:
    try:
        record = await consent_service.execute_or_confirm_deadline_extension(
            db=db,
            user=current_user,
            deal_id=deal_id,
            new_deadline=new_deadline,
            tx_hash=tx_hash,
        )
        return DeadlineExtensionRead.model_validate(record)
    except consent_service.ConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except consent_service.ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/deals/{deal_id}/history",
    response_model=AgreementLifecycleHistoryResponse,
    summary="Get complete audit history of agreement amendments and deadline extensions",
)
async def get_agreement_history(
    deal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AgreementLifecycleHistoryResponse:
    try:
        return await consent_service.get_agreement_lifecycle_history(
            db=db,
            user=current_user,
            deal_id=deal_id,
        )
    except consent_service.NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
