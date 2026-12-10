"""Pydantic schemas for cryptographic agreement consent (EIP-712)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional, Union

from pydantic import BaseModel, Field, StrictInt, field_validator

from app.core.numeric import UINT256_MAX, UNIX_TIMESTAMP_MAX
from app.core.token_conversion import (
    JS_MAX_SAFE_INTEGER,
    BaseUnitStr,
    sanitize_eip712_uint256_field,
    to_exact_uint256_str,
)


_CONSENT_UINT256_FIELD_BOUNDS: dict[str, tuple[int, int]] = {
    "agreementVersion": (1, UINT256_MAX),
    "feeBps": (0, 500),
    "deliveryDeadline": (1, UNIX_TIMESTAMP_MAX),
    "deadline": (1, UNIX_TIMESTAMP_MAX),
}
_EXTENSION_UINT256_FIELD_BOUNDS: dict[str, tuple[int, int]] = {
    "chainDealId": (0, UINT256_MAX),
    "currentDeadline": (0, UNIX_TIMESTAMP_MAX),
    "newDeadline": (1, UNIX_TIMESTAMP_MAX),
    "deadline": (1, UNIX_TIMESTAMP_MAX),
}


def _validate_strict_domain(domain: Any) -> dict[str, Any]:
    if not isinstance(domain, dict):
        raise ValueError("EIP-712 domain must be a dictionary.")
    validated = dict(domain)
    if "chainId" in validated:
        raw_cid = validated["chainId"]
        if isinstance(raw_cid, bool) or not isinstance(raw_cid, int):
            raise ValueError("domain.chainId must be a genuine positive integer (not bool, float, or string).")
        if raw_cid < 1 or raw_cid > UINT256_MAX:
            raise ValueError(f"domain.chainId out of valid uint256 chain ID range: {raw_cid}")
        validated["chainId"] = sanitize_eip712_uint256_field(raw_cid, field_name="domain.chainId", always_str=False)
    return validated


def _sanitize_challenge_message(
    msg: Any,
    *,
    always_str_fields: tuple[str, ...] = (),
    int_field_bounds: dict[str, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    if not isinstance(msg, dict):
        raise ValueError("EIP-712 message must be a dictionary.")
    sanitized = dict(msg)
    for field in always_str_fields:
        if field in sanitized:
            sanitized[field] = to_exact_uint256_str(sanitized[field], field_name=field)
    if int_field_bounds:
        for field, (min_val, max_val) in int_field_bounds.items():
            if field in sanitized:
                raw = sanitized[field]
                if isinstance(raw, bool):
                    raise ValueError(f"{field} cannot be a boolean.")
                if isinstance(raw, float):
                    raise ValueError(f"{field} cannot be a float.")
                if isinstance(raw, str):
                    # Allow only canonical decimal string if representing an unsafe uint256 > JS_MAX_SAFE_INTEGER
                    exact = to_exact_uint256_str(raw, field_name=field)
                    int_val = int(exact)
                    if int_val <= JS_MAX_SAFE_INTEGER:
                        raise ValueError(
                            f"{field} must be provided as an int, not string '{raw}'."
                        )
                elif not isinstance(raw, int):
                    raise ValueError(f"{field} must be an int, got {type(raw).__name__}.")
                sanitized_val = sanitize_eip712_uint256_field(raw, field_name=field, always_str=False)
                numeric_val = int(sanitized_val)
                if numeric_val < min_val or numeric_val > max_val:
                    raise ValueError(f"{field} out of valid bounds [{min_val}, {max_val}]: {numeric_val}")
                sanitized[field] = sanitized_val
    return sanitized


class ConsentPartyDetail(BaseModel):
    user_id: uuid.UUID
    wallet_address: str
    signed_at: datetime
    chain_id: StrictInt = Field(..., ge=1)
    agreement_hash: str

    model_config = {"from_attributes": True}


class ConsentStatusResponse(BaseModel):
    offer_id: uuid.UUID
    deal_id: Optional[uuid.UUID] = None
    agreement_hash: str
    buyer_consented: bool
    seller_consented: bool
    both_consented: bool
    can_fund: bool
    buyer_consent: Optional[ConsentPartyDetail] = None
    seller_consent: Optional[ConsentPartyDetail] = None


class ConsentChallengeResponse(BaseModel):
    domain: dict[str, Any]
    types: dict[str, list[dict[str, str]]]
    primary_type: str = "AgreementConsent"
    message: dict[str, Any]
    nonce: str
    deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)

    @field_validator("domain", mode="before")
    @classmethod
    def validate_domain_fields(cls, v: Any) -> dict[str, Any]:
        return _validate_strict_domain(v)

    @field_validator("message", mode="before")
    @classmethod
    def normalize_message_uint256_fields(cls, v: Any) -> dict[str, Any]:
        return _sanitize_challenge_message(
            v,
            always_str_fields=("amount",),
            int_field_bounds=_CONSENT_UINT256_FIELD_BOUNDS,
        )

    @property
    def typed_data(self) -> dict[str, Any]:
        """Return the complete EIP-712 structured data dict for signable messages."""
        return {
            "types": self.types,
            "primaryType": self.primary_type,
            "domain": self.domain,
            "message": self.message,
        }

    @property
    def challenge_id(self) -> str:
        """Alias nonce as challenge_id for convenience in client/test abstractions."""
        return self.nonce


class ConsentVerifyRequest(BaseModel):
    nonce: Optional[str] = Field(
        None,
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-fA-F]{64}$",
        description="64-character hexadecimal challenge nonce",
    )
    challenge_id: Optional[str] = None
    signature: str = Field(
        ...,
        min_length=132,
        max_length=132,
        pattern=r"^0x[0-9a-fA-F]{130}$",
        description="EIP-712 signature (0x + 130 hex characters)",
    )

    @field_validator("signature", mode="before")
    @classmethod
    def normalize_signature(cls, v: Any) -> Any:
        if isinstance(v, str):
            v_str = v.strip()
            if len(v_str) == 130 and not v_str.startswith("0x"):
                return "0x" + v_str
        return v

    def model_post_init(self, __context: Any) -> None:
        if not self.nonce and self.challenge_id:
            self.nonce = self.challenge_id
        if not self.nonce:
            raise ValueError("Challenge nonce (or challenge_id) is required.")


class ConsentVerifyResponse(BaseModel):
    status: str = "success"
    verified: bool = True
    offer_id: uuid.UUID
    deal_id: Optional[uuid.UUID] = None
    party_role: str
    signer_wallet: str
    agreement_hash: str
    both_consented: bool
    can_fund: bool


# ---------------------------------------------------------------------------
# Phase 5E.2: Contract-Ready Dual-Consent Funding Payload Schemas
# ---------------------------------------------------------------------------

class CommercialAgreementPayload(BaseModel):
    """
    Authoritative commercial terms strictly matching the Solidity CommercialAgreement struct (V2).
    Field order & types:
      - bytes32 agreementHash
      - string offerId
      - string dealId
      - address payable buyer
      - address payable seller
      - uint256 amount (Wei as decimal string)
      - uint256 deliveryDeadline
    """
    agreementHash: str = Field(..., description="Keccak-256 canonical agreement terms hash (0x + 64 hex)")
    offerId: str = Field(..., description="Authoritative marketplace offer UUID string")
    dealId: str = Field(..., description="Authoritative marketplace escrow deal UUID string")
    buyer: str = Field(..., description="Registered buyer checksummed wallet address")
    seller: str = Field(..., description="Registered seller checksummed wallet address")
    amount: str = Field(..., description="Escrow deposit amount in Wei as decimal string to prevent precision loss")
    deliveryDeadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX, description="Unix timestamp deadline for seller delivery")

    @field_validator("amount", mode="before")
    @classmethod
    def validate_and_wrap_amount_before(cls, v: Any) -> str:
        return str(to_exact_uint256_str(v, field_name="amount"))

    @field_validator("amount", mode="after")
    @classmethod
    def validate_and_wrap_amount(cls, v: str) -> BaseUnitStr:
        return to_exact_uint256_str(v, field_name="amount")

    @property
    def amount_wei(self) -> int:
        return int(self.amount)

    model_config = {"from_attributes": True}


class CommercialAgreementV3Payload(BaseModel):
    """
    Authoritative commercial terms strictly matching the Solidity CommercialAgreementV3 struct.
    Field order & types:
      - bytes32 agreementHash
      - bytes32 previousAgreementHash
      - uint256 agreementVersion
      - string offerId
      - string dealId
      - address buyer
      - address seller
      - address token
      - uint256 amount
      - uint256 feeBps
      - address treasury
      - uint256 deliveryDeadline
    """
    agreementHash: str = Field(..., description="Keccak-256 canonical agreement terms hash (0x + 64 hex)")
    previousAgreementHash: str = Field(..., description="Prior agreement hash or 32 zero bytes")
    agreementVersion: StrictInt = Field(1, ge=1, description="Agreement version (starts at 1)")
    offerId: str = Field(..., description="Authoritative marketplace offer UUID string")
    dealId: str = Field(..., description="Authoritative marketplace escrow deal UUID string")
    buyer: str = Field(..., description="Registered buyer checksummed wallet address")
    seller: str = Field(..., description="Registered seller checksummed wallet address")
    token: str = Field(..., description="Token contract address or zero address sentinel for ETH")
    amount: str = Field(..., description="Escrow deposit amount in base units as decimal string")
    feeBps: StrictInt = Field(..., ge=0, le=500, description="Platform fee in basis points")
    treasury: str = Field(..., description="Platform treasury fee recipient address")
    deliveryDeadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX, description="Unix timestamp deadline for seller delivery")

    @property
    def fee_bps(self) -> int:
        return self.feeBps

    @property
    def amount_wei(self) -> int:
        return int(self.amount)

    @field_validator("amount", mode="before")
    @classmethod
    def wrap_amount_before(cls, v: Any) -> str:
        return str(to_exact_uint256_str(v, field_name="amount"))

    @field_validator("amount", mode="after")
    @classmethod
    def wrap_amount(cls, v: str) -> BaseUnitStr:
        return to_exact_uint256_str(v, field_name="amount")

    model_config = {"from_attributes": True}


class PartyConsentProofPayload(BaseModel):
    """
    Cryptographic consent proof strictly matching the Solidity PartyConsentProof struct.
    Field order & types:
      - string nonce
      - uint256 deadline
      - bytes signature
    """
    nonce: str = Field(..., description="Single-use challenge nonce (64-character hex)")
    deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX, description="Consent expiration timestamp")
    signature: str = Field(..., description="65-byte ECDSA signature (0x + 130 hex characters)")

    model_config = {"from_attributes": True}


class ContractFundingPayloadResponse(BaseModel):
    """
    Complete contract-ready dual-consent funding payload for fundDealWithConsent.
    """
    deal_id: uuid.UUID = Field(..., description="Authoritative escrow deal UUID")
    agreement: Union[CommercialAgreementV3Payload, CommercialAgreementPayload] = Field(
        ..., description="Authoritative CommercialAgreement parameters"
    )
    buyerConsent: PartyConsentProofPayload = Field(..., description="Buyer's cryptographic consent proof")
    sellerConsent: PartyConsentProofPayload = Field(..., description="Seller's cryptographic consent proof")
    contract_address: Optional[str] = Field(None, description="Configured escrow contract address")
    contract_version: Optional[str] = Field("v2", description="Target escrow contract version ('v2' or 'v3')")

    @property
    def commercial_agreement(self) -> Union[CommercialAgreementV3Payload, CommercialAgreementPayload]:
        return self.agreement

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Phase 6.2.2.3.7: V3 Pre-Funding Agreement Amendment & Deadline Extension Schemas
# ---------------------------------------------------------------------------

class ProposeAmendmentRequest(BaseModel):
    """
    Request payload to propose a new pre-funding agreement amendment (v2..vN).
    Token address, currency, and decimals are immutable across amendments.
    """
    token_address: Optional[str] = Field(None, description="Immutable; rejected if attempting to change")
    currency: Optional[str] = Field(None, description="Immutable; rejected if attempting to change")
    token_decimals: Optional[StrictInt] = Field(None, ge=0, le=255, description="Immutable; rejected if attempting to change")
    amount: Optional[str] = Field(None, description="Optional new amount in token decimal representation")
    amount_base_units: Optional[str] = Field(None, description="Optional new amount in exact integer base units")
    delivery_deadline: Optional[StrictInt] = Field(None, gt=0, le=UNIX_TIMESTAMP_MAX, description="Optional new delivery deadline timestamp")


class AgreementAmendmentRead(BaseModel):
    """
    Representation of an agreement amendment record.
    """
    id: uuid.UUID
    deal_id: uuid.UUID
    agreement_version: StrictInt = Field(..., ge=1)
    previous_agreement_hash: str
    agreement_hash: str
    token_address: str
    token_symbol: str
    token_decimals: StrictInt = Field(..., ge=0, le=255)
    amount_base_units: str
    amount_eth: float
    fee_bps: StrictInt = Field(..., ge=0, le=500)
    treasury_address: str
    delivery_deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)
    chain_id: StrictInt = Field(..., ge=1)
    contract_address: str
    contract_version: str
    status: str
    registration_tx_hash: Optional[str] = None
    registered_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ContractRegistrationPayloadResponse(BaseModel):
    """
    Payload for on-chain registerAgreementAmendment or registerInitialAgreement.
    """
    deal_id: uuid.UUID
    agreement: CommercialAgreementV3Payload
    buyerConsent: PartyConsentProofPayload
    sellerConsent: PartyConsentProofPayload
    contract_address: str
    chain_id: StrictInt = Field(..., ge=1)

    model_config = {"from_attributes": True}


class ProposeDeadlineExtensionRequest(BaseModel):
    """
    Request to propose or initiate a post-funding delivery deadline extension.
    """
    new_deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX, description="Proposed new Unix timestamp delivery deadline (> current)")


class DeadlineExtensionChallengeResponse(BaseModel):
    """
    EIP-712 challenge response specifically for DeadlineExtension typed data.
    """
    domain: dict[str, Any]
    types: dict[str, list[dict[str, str]]]
    primary_type: str = "DeadlineExtension"
    message: dict[str, Any]
    nonce: str
    deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)

    @field_validator("domain", mode="before")
    @classmethod
    def validate_extension_domain_fields(cls, v: Any) -> dict[str, Any]:
        return _validate_strict_domain(v)

    @field_validator("message", mode="before")
    @classmethod
    def normalize_extension_message_uint256s(cls, v: Any) -> dict[str, Any]:
        return _sanitize_challenge_message(
            v,
            always_str_fields=(),
            int_field_bounds=_EXTENSION_UINT256_FIELD_BOUNDS,
        )

    @property
    def typed_data(self) -> dict[str, Any]:
        return {
            "types": self.types,
            "primaryType": self.primary_type,
            "domain": self.domain,
            "message": self.message,
        }

    model_config = {"from_attributes": True}


class ContractDeadlineExtensionPayloadResponse(BaseModel):
    """
    Contract-ready payload for calling CipherTradeEscrowV3.extendDeliveryDeadline.
    """
    deal_id: uuid.UUID
    chain_deal_id: StrictInt = Field(..., ge=0)
    new_deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)
    buyerProof: PartyConsentProofPayload
    sellerProof: PartyConsentProofPayload
    contract_address: str
    chain_id: StrictInt = Field(..., ge=1)

    model_config = {"from_attributes": True}


class DeadlineExtensionRead(BaseModel):
    """
    Historical record of an executed deadline extension.
    """
    id: uuid.UUID
    deal_id: uuid.UUID
    chain_deal_id: StrictInt = Field(..., ge=0)
    deal_uuid_hash: str
    agreement_hash: str
    old_deadline: StrictInt = Field(..., ge=0, le=UNIX_TIMESTAMP_MAX)
    new_deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)
    chain_id: StrictInt = Field(..., ge=1)
    contract_address: str
    status: str
    extension_tx_hash: Optional[str] = None
    executed_at: datetime
    created_at: datetime

    model_config = {"from_attributes": True}


class AgreementLifecycleHistoryResponse(BaseModel):
    """
    Full immutable audit history of amendments and deadline extensions for a deal.
    """
    deal_id: uuid.UUID
    current_version: StrictInt = Field(..., ge=1)
    current_agreement_hash: str
    original_funding_agreement_hash: Optional[str] = None
    current_deadline: StrictInt = Field(..., gt=0, le=UNIX_TIMESTAMP_MAX)
    amendments: list[AgreementAmendmentRead] = []
    deadline_extensions: list[DeadlineExtensionRead] = []

    model_config = {"from_attributes": True}
