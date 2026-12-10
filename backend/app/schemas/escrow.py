"""Pydantic schemas for Escrow deal references."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field, StrictInt, field_validator

from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX, validate_base_units_str
from app.models.models import EscrowState


class EscrowDealCreate(BaseModel):
    offer_id: uuid.UUID
    amount_eth: Optional[float] = Field(None, gt=0)
    amount: Optional[float] = Field(None, gt=0)
    amount_base_units: Optional[str] = None
    currency: Optional[str] = None
    token_address: Optional[str] = None
    token_decimals: Optional[StrictInt] = Field(None, ge=0, le=255)
    contract_version: Optional[str] = None
    deadline_ts: Optional[StrictInt] = Field(None, gt=0, le=UNIX_TIMESTAMP_MAX, description="Unix timestamp passed to fundDeal()")
    agreement_hash: Optional[str] = Field(None, max_length=66)

    @field_validator("amount_base_units", mode="before")
    @classmethod
    def validate_create_amount_base_units(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("amount_base_units must be an exact base-10 integer string.")
        try:
            return validate_base_units_str(v, field_name="amount_base_units", allow_none=False)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc


class CanonicalAgreementResponse(BaseModel):
    deal_id: Optional[uuid.UUID] = None
    offer_id: uuid.UUID
    agreement_hash: str = Field(..., pattern=r"^0x[0-9a-fA-F]{64}$")
    canonical_agreement: dict[str, Any]
    schema_version: str


class VerifyFundingRequest(BaseModel):
    tx_hash: str = Field(
        ...,
        min_length=66,
        max_length=66,
        pattern=r"^0x[0-9a-fA-F]{64}$",
        description="Ethereum transaction hash of the fundDeal() invocation (0x + 64 hex characters)",
    )


class EscrowDealRead(BaseModel):
    id: uuid.UUID
    offer_id: uuid.UUID
    buyer_id: uuid.UUID
    seller_id: uuid.UUID
    chain_deal_id: Optional[StrictInt] = Field(None, ge=0)
    fund_tx_hash: Optional[str]
    amount_eth: float
    chain_id: Optional[StrictInt] = Field(None, ge=1)
    token_address: Optional[str] = None
    token_symbol: Optional[str] = "ETH"
    token_decimals: Optional[StrictInt] = Field(18, ge=0, le=255)
    amount_base_units: Optional[str] = None
    fee_bps: Optional[StrictInt] = Field(None, ge=0, le=500)
    treasury_address: Optional[str] = None
    agreement_version: Optional[StrictInt] = Field(1, ge=1)
    previous_agreement_hash: Optional[str] = None
    deadline_ts: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)
    agreement_hash: Optional[str]
    on_chain_state: Optional[EscrowState]
    contract_address: Optional[str] = None
    contract_version: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    @field_validator("amount_base_units", mode="before")
    @classmethod
    def validate_exact_amount_base_units(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, (float, bool)):
            raise ValueError("amount_base_units must be an exact base-10 integer string, not float or bool.")
        if isinstance(v, int):
            v = str(v)
        try:
            return validate_base_units_str(v, field_name="amount_base_units", allow_none=False)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc

    model_config = {"from_attributes": True}


class EscrowTransactionRead(EscrowDealRead):
    requirement_title: Optional[str] = None
    requirement_category: Optional[str] = None
    offer_terms: Optional[str] = None
    buyer_display_name: Optional[str] = None
    buyer_wallet_address: Optional[str] = None
    seller_display_name: Optional[str] = None
    seller_wallet_address: Optional[str] = None


class PaginatedEscrowDeals(BaseModel):
    items: list[EscrowTransactionRead]
    total: int
    page: int
    page_size: int


class EscrowTokenRead(BaseModel):
    chain_id: StrictInt = Field(..., ge=1)
    token_address: str
    symbol: str
    name: str
    decimals: StrictInt = Field(..., ge=0, le=255)
    token_type: str
    is_native: bool
    is_enabled: bool
    operator_funding_permitted: bool
    on_chain_allowed: bool
    is_funding_permitted: bool
    can_fund: bool
    trust_level: str
    verification_failure_reason: Optional[str] = None
    verified_at: Optional[float] = None


class EscrowTokenListResponse(BaseModel):
    chain_id: StrictInt = Field(..., ge=1)
    v3_contract_address: Optional[str] = None
    tokens: list[EscrowTokenRead]


