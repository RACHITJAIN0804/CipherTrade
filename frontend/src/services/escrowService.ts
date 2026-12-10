import { getAddress, isAddress } from 'ethers';
import { apiClient } from './api.ts';
import {
  CHAIN_ID_ANVIL,
  ESCROW_CONTRACT_ADDRESS,
  ESCROW_V2_CONTRACT_ADDRESS,
  SUPPORTED_CHAIN_IDS,
  ZERO_ADDRESS,
  getConfiguredDefaultChainId,
  resolveAuthoritativeContractVersion,
  resolveConfiguredContractAddress,
  resolveEscrowContractConfig,
  type EnvSource,
} from '../config/contracts.ts';
import {
  JS_MAX_SAFE_INTEGER_BIGINT,
  computeV3FeeBreakdown,
  formatTokenUnitsExact,
  parseExactUint256,
  parseSafeJsInt,
  parseUnixTimestamp,
  toJsonSafeUint256,
} from '../utils/numeric.ts';
import type { ContractFundingPayload } from './contractService.ts';
import type {
  AgreementAmendment,
  AgreementLifecycleHistory,
  DeadlineExtension,
  EscrowContractVersion,
  EscrowDeal,
  EscrowDealDisplayModel,
  EscrowState,
  EscrowTokenListResponse,
  EscrowTransaction,
  PaginatedEscrowDeals,
  ProposeAmendmentRequest,
} from '../types/index.ts';

export interface EscrowDealCreate {
  offer_id: string;
  amount_eth?: number;
  amount?: number;
  amount_base_units?: string;
  currency?: string;
  token_address?: string;
  token_decimals?: number;
  contract_version?: string;
  deadline_ts?: number;
  agreement_hash?: string;
}

export interface CanonicalAgreementResponse {
  deal_id?: string | null;
  offer_id: string;
  agreement_hash: string;
  canonical_agreement: Record<string, unknown>;
  schema_version: string;
}

export interface ConsentPartyDetail {
  user_id: string;
  wallet_address: string;
  signed_at: string;
  chain_id: number;
  agreement_hash: string;
}

export interface ConsentStatusResponse {
  offer_id: string;
  deal_id?: string | null;
  agreement_hash: string;
  buyer_consented: boolean;
  seller_consented: boolean;
  both_consented: boolean;
  can_fund: boolean;
  buyer_consent?: ConsentPartyDetail | null;
  seller_consent?: ConsentPartyDetail | null;
}

export interface Eip712TypedField {
  name: string;
  type: string;
}

export interface ConsentChallengeResponse {
  domain: {
    name: string;
    version: string;
    chainId: number;
    verifyingContract: string;
  };
  types: Record<string, Eip712TypedField[]>;
  primary_type: string;
  message: Record<string, unknown> & {
    agreementHash: string;
    partyRole: string;
    signer: string;
    nonce: string;
    deadline: number;
  };
  nonce: string;
  deadline: number;
}

export interface ConsentVerifyRequest {
  nonce: string;
  signature: string;
}

export interface ConsentVerifyResponse {
  status: string;
  verified?: boolean;
  offer_id: string;
  deal_id?: string | null;
  party_role: string;
  signer_wallet: string;
  agreement_hash: string;
  both_consented: boolean;
  can_fund: boolean;
}

export interface ContractRegistrationPayloadResponse {
  deal_id: string;
  agreement: Record<string, unknown>;
  buyerConsent: { nonce: string; deadline: number | string; signature: string };
  sellerConsent: { nonce: string; deadline: number | string; signature: string };
  contract_address: string;
  chain_id: number;
}

export interface ContractDeadlineExtensionPayloadResponse {
  deal_id: string;
  chain_deal_id: number | string;
  new_deadline: number | string;
  buyerProof: { nonce: string; deadline: number | string; signature: string };
  sellerProof: { nonce: string; deadline: number | string; signature: string };
  contract_address: string;
  chain_id: number;
}

export interface VerifyFundingPayload {
  tx_hash: string;
}

export interface ListDealsParams {
  page?: number;
  page_size?: number;
  deal_state?: EscrowState;
}

// Authoritative EIP-712 type ordering aligned verbatim with CipherTradeEscrowV3.sol & backend consent_service.py
export const V3_AGREEMENT_CONSENT_FIELDS: readonly Eip712TypedField[] = [
  { name: 'agreementHash', type: 'bytes32' },
  { name: 'previousAgreementHash', type: 'bytes32' },
  { name: 'agreementVersion', type: 'uint256' },
  { name: 'offerId', type: 'string' },
  { name: 'dealId', type: 'string' },
  { name: 'buyer', type: 'address' },
  { name: 'seller', type: 'address' },
  { name: 'token', type: 'address' },
  { name: 'amount', type: 'uint256' },
  { name: 'feeBps', type: 'uint256' },
  { name: 'treasury', type: 'address' },
  { name: 'deliveryDeadline', type: 'uint256' },
  { name: 'partyRole', type: 'string' },
  { name: 'signer', type: 'address' },
  { name: 'nonce', type: 'string' },
  { name: 'deadline', type: 'uint256' },
] as const;

export const V3_DEADLINE_EXTENSION_FIELDS: readonly Eip712TypedField[] = [
  { name: 'chainDealId', type: 'uint256' },
  { name: 'dealUuidHash', type: 'bytes32' },
  { name: 'agreementHash', type: 'bytes32' },
  { name: 'buyer', type: 'address' },
  { name: 'seller', type: 'address' },
  { name: 'currentDeadline', type: 'uint256' },
  { name: 'newDeadline', type: 'uint256' },
  { name: 'partyRole', type: 'string' },
  { name: 'signer', type: 'address' },
  { name: 'nonce', type: 'string' },
  { name: 'deadline', type: 'uint256' },
] as const;

// ─── Serialization / Normalization Helpers ───────────────────────────────────

function normalizeOptionalString(val: unknown): string | null {
  if (val === undefined || val === null) return null;
  if (typeof val !== 'string') {
    throw new Error(`Expected string or null, got ${typeof val}.`);
  }
  return val;
}

function normalizeOptionalInt(val: unknown, fieldName: string): number | null {
  if (val === undefined || val === null) return null;
  return parseSafeJsInt(val, fieldName, { allowZero: true });
}

/**
 * Normalize an EscrowDeal / EscrowTransaction from backend JSON, preserving all 9 V3 fields
 * and exact base-unit strings without coercing missing fields into fabricated defaults.
 */
export function normalizeEscrowTransaction(raw: Record<string, unknown>): EscrowTransaction {
  if (!raw || typeof raw !== 'object') {
    throw new Error('Invalid escrow transaction payload.');
  }

  let amountBaseUnits: string | null | undefined;
  if ('amount_base_units' in raw) {
    const rawUnits = raw.amount_base_units;
    if (rawUnits === null || rawUnits === undefined) {
      amountBaseUnits = rawUnits as null | undefined;
    } else if (typeof rawUnits === 'string') {
      amountBaseUnits = parseExactUint256(rawUnits, 'amount_base_units', { allowZero: true }).toString();
    } else {
      throw new Error(`amount_base_units must be an exact base-10 string or null, got ${typeof rawUnits}.`);
    }
  }

  let chainDealIdExact: string | null = null;
  let chainDealIdSafe: number | null = null;
  if (raw.chain_deal_id !== null && raw.chain_deal_id !== undefined) {
    const parsedChainDealId = parseExactUint256(raw.chain_deal_id, 'chain_deal_id', { allowZero: true });
    chainDealIdExact = parsedChainDealId.toString();
    chainDealIdSafe =
      parsedChainDealId <= JS_MAX_SAFE_INTEGER_BIGINT ? Number(parsedChainDealId) : null;
  }

  let deadlineTsExact: string | null | undefined;
  let deadlineTsSafe: number | null = undefined as unknown as number | null;
  if ('deadline_ts' in raw) {
    const parsedDeadline = parseUnixTimestamp(raw.deadline_ts, 'deadline_ts', { allowZero: true });
    deadlineTsExact = parsedDeadline.toString();
    deadlineTsSafe =
      parsedDeadline <= JS_MAX_SAFE_INTEGER_BIGINT ? Number(parsedDeadline) : null;
  }

  const normalized: EscrowTransaction = {
    id: String(raw.id),
    offer_id: String(raw.offer_id),
    buyer_id: String(raw.buyer_id),
    seller_id: String(raw.seller_id),
    chain_deal_id: chainDealIdSafe,
    chain_deal_id_exact: chainDealIdExact,
    fund_tx_hash: normalizeOptionalString(raw.fund_tx_hash),
    amount_eth: typeof raw.amount_eth === 'number' ? raw.amount_eth : Number(raw.amount_eth ?? 0),
    deadline_ts: deadlineTsSafe,
    ...(deadlineTsExact !== undefined ? { deadline_ts_exact: deadlineTsExact } : {}),
    agreement_hash: normalizeOptionalString(raw.agreement_hash),
    on_chain_state: (raw.on_chain_state ?? null) as EscrowState | null,
    contract_address: normalizeOptionalString(raw.contract_address),
    contract_version: normalizeOptionalString(raw.contract_version),
    created_at: String(raw.created_at),
    updated_at: String(raw.updated_at),
  };

  if ('chain_id' in raw) normalized.chain_id = normalizeOptionalInt(raw.chain_id, 'chain_id');
  if ('token_address' in raw) normalized.token_address = normalizeOptionalString(raw.token_address);
  if ('token_symbol' in raw) normalized.token_symbol = normalizeOptionalString(raw.token_symbol);
  if ('token_decimals' in raw) normalized.token_decimals = normalizeOptionalInt(raw.token_decimals, 'token_decimals');
  if ('amount_base_units' in raw) normalized.amount_base_units = amountBaseUnits ?? null;
  if ('fee_bps' in raw) normalized.fee_bps = normalizeOptionalInt(raw.fee_bps, 'fee_bps');
  if ('treasury_address' in raw) normalized.treasury_address = normalizeOptionalString(raw.treasury_address);
  if ('agreement_version' in raw) {
    normalized.agreement_version = normalizeOptionalInt(raw.agreement_version, 'agreement_version');
  }
  if ('previous_agreement_hash' in raw) {
    normalized.previous_agreement_hash = normalizeOptionalString(raw.previous_agreement_hash);
  }

  if ('requirement_title' in raw) normalized.requirement_title = normalizeOptionalString(raw.requirement_title);
  if ('requirement_category' in raw) normalized.requirement_category = normalizeOptionalString(raw.requirement_category);
  if ('offer_terms' in raw) normalized.offer_terms = normalizeOptionalString(raw.offer_terms);
  if ('buyer_display_name' in raw) normalized.buyer_display_name = normalizeOptionalString(raw.buyer_display_name);
  if ('buyer_wallet_address' in raw) normalized.buyer_wallet_address = normalizeOptionalString(raw.buyer_wallet_address);
  if ('seller_display_name' in raw) normalized.seller_display_name = normalizeOptionalString(raw.seller_display_name);
  if ('seller_wallet_address' in raw) normalized.seller_wallet_address = normalizeOptionalString(raw.seller_wallet_address);

  return normalized;
}

/**
 * Construct a precision-safe display model from an EscrowDeal / EscrowTransaction.
 */
export function buildEscrowDealDisplayModel(deal: EscrowDeal): EscrowDealDisplayModel {
  const symbol = deal.token_symbol || 'ETH';
  const decimals = deal.token_decimals ?? (symbol === 'ETH' ? 18 : null);
  const amountBaseUnits = deal.amount_base_units ?? null;

  let formattedAmount = `${deal.amount_eth} ${symbol}`;
  if (amountBaseUnits !== null && decimals !== null) {
    formattedAmount = `${formatTokenUnitsExact(amountBaseUnits, decimals)} ${symbol}`;
  }

  let formattedFeePercent: string | null = null;
  let formattedFeeAmount: string | null = null;
  let formattedNetSellerAmount: string | null = null;

  if (
    deal.fee_bps !== null &&
    deal.fee_bps !== undefined &&
    amountBaseUnits !== null &&
    decimals !== null
  ) {
    const breakdown = computeV3FeeBreakdown(amountBaseUnits, deal.fee_bps, decimals);
    formattedFeePercent = breakdown.feePercentFormatted;
    formattedFeeAmount = `${breakdown.feeFormatted} ${symbol}`;
    formattedNetSellerAmount = `${breakdown.netSellerFormatted} ${symbol}`;
  } else if (deal.fee_bps !== null && deal.fee_bps !== undefined) {
    formattedFeePercent = `${(deal.fee_bps / 100).toFixed(2).replace(/\.00$/, '')}%`;
  }

  return {
    id: deal.id,
    contractVersion: deal.contract_version ?? null,
    contractAddress: deal.contract_address ?? null,
    chainId: deal.chain_id ?? null,
    chainDealIdExact:
      deal.chain_deal_id_exact ??
      (deal.chain_deal_id !== null && deal.chain_deal_id !== undefined
        ? String(deal.chain_deal_id)
        : null),
    deadlineTsExact:
      deal.deadline_ts_exact ??
      (deal.deadline_ts !== null && deal.deadline_ts !== undefined
        ? String(deal.deadline_ts)
        : null),
    tokenSymbol: symbol,
    tokenAddress: deal.token_address ?? null,
    tokenDecimals: decimals,
    amountBaseUnits,
    formattedAmount,
    feeBps: deal.fee_bps ?? null,
    formattedFeePercent,
    formattedFeeAmount,
    formattedNetSellerAmount,
    treasuryAddress: deal.treasury_address ?? null,
    agreementVersion: deal.agreement_version ?? null,
    previousAgreementHash: deal.previous_agreement_hash ?? null,
    agreementHash: deal.agreement_hash ?? null,
  };
}

// ─── API Client Methods ──────────────────────────────────────────────────────

/**
 * Create or retrieve an off-chain EscrowDeal linked to an accepted Offer.
 */
export async function createEscrowDeal(data: EscrowDealCreate): Promise<EscrowDeal> {
  const res = await apiClient.post<EscrowDeal>('/escrow/deals', data);
  return normalizeEscrowTransaction(res.data as unknown as Record<string, unknown>);
}

/**
 * Fetch an EscrowDeal record with transaction context by its backend UUID.
 */
export async function getEscrowDeal(id: string): Promise<EscrowTransaction> {
  const res = await apiClient.get<EscrowTransaction>(`/escrow/${id}`);
  return normalizeEscrowTransaction(res.data as unknown as Record<string, unknown>);
}

/**
 * Fetch an EscrowDeal record linked to a specific Offer UUID.
 */
export async function getEscrowDealByOffer(offerId: string): Promise<EscrowDeal> {
  const res = await apiClient.get<EscrowDeal>(`/escrow/deals/by-offer/${offerId}`);
  return normalizeEscrowTransaction(res.data as unknown as Record<string, unknown>);
}

/**
 * Fetch paginated escrow deals where the authenticated user is the buyer.
 */
export async function listBuyerDeals(params?: ListDealsParams): Promise<PaginatedEscrowDeals> {
  const res = await apiClient.get<PaginatedEscrowDeals>('/escrow/deals/buyer', { params });
  return {
    ...res.data,
    items: (res.data.items || []).map((item) =>
      normalizeEscrowTransaction(item as unknown as Record<string, unknown>)
    ),
  };
}

/**
 * Fetch paginated escrow deals where the authenticated user is the seller.
 */
export async function listSellerDeals(params?: ListDealsParams): Promise<PaginatedEscrowDeals> {
  const res = await apiClient.get<PaginatedEscrowDeals>('/escrow/deals/seller', { params });
  return {
    ...res.data,
    items: (res.data.items || []).map((item) =>
      normalizeEscrowTransaction(item as unknown as Record<string, unknown>)
    ),
  };
}

/**
 * Trigger backend on-chain state sync for a deal.
 */
export async function syncDealState(dealId: string): Promise<EscrowTransaction> {
  const res = await apiClient.post<EscrowTransaction>(`/escrow/deals/${dealId}/sync`);
  return normalizeEscrowTransaction(res.data as unknown as Record<string, unknown>);
}

/**
 * Submit an on-chain transaction hash to the backend verification endpoint.
 * POST /api/v1/escrow/deals/{deal_id}/verify-funding
 */
export async function verifyFunding(dealId: string, txHash: string): Promise<EscrowDeal> {
  const payload: VerifyFundingPayload = { tx_hash: txHash };
  const res = await apiClient.post<EscrowDeal>(`/escrow/deals/${dealId}/verify-funding`, payload);
  return normalizeEscrowTransaction(res.data as unknown as Record<string, unknown>);
}

/**
 * Fetch deployed escrow contract info and ABI metadata from the backend.
 */
export async function getContractInfo(): Promise<{
  address: string | null;
  v2_address?: string | null;
  v3_address?: string | null;
  rpc_url?: string;
  chain_id?: number;
  abi?: unknown;
  v3_abi?: unknown;
  configured?: boolean;
}> {
  const res = await apiClient.get('/escrow/contract-info');
  return res.data;
}

/**
 * Fetch chain-scoped V3 supported token registry metadata from the backend.
 * GET /api/v1/escrow/tokens
 */
export async function listEscrowTokens(chainId?: number): Promise<EscrowTokenListResponse> {
  const params = chainId !== undefined ? { chain_id: chainId } : undefined;
  const res = await apiClient.get<EscrowTokenListResponse>('/escrow/tokens', { params });
  return res.data;
}

/**
 * Fetch authoritative canonical agreement and hash for an escrow deal.
 */
export async function getCanonicalAgreement(dealId: string): Promise<CanonicalAgreementResponse> {
  const res = await apiClient.get<CanonicalAgreementResponse>(`/escrow/deals/${dealId}/agreement`);
  return res.data;
}

/**
 * Fetch authoritative canonical agreement and hash for an accepted offer.
 */
export async function getCanonicalAgreementByOffer(offerId: string): Promise<CanonicalAgreementResponse> {
  const res = await apiClient.get<CanonicalAgreementResponse>(`/escrow/offers/${offerId}/agreement`);
  return res.data;
}

/**
 * Fetch cryptographic agreement consent status for an escrow deal or offer.
 */
export async function getConsentStatus(
  targetId: string,
  isOfferId = false
): Promise<ConsentStatusResponse> {
  const endpoint = isOfferId
    ? `/escrow/offers/${targetId}/consent`
    : `/escrow/deals/${targetId}/consent`;
  const res = await apiClient.get<ConsentStatusResponse>(endpoint);
  return res.data;
}

/**
 * Request an EIP-712 agreement consent challenge for an escrow deal or offer.
 */
export async function requestConsentChallenge(
  targetId: string,
  isOfferId = false
): Promise<ConsentChallengeResponse> {
  const endpoint = isOfferId
    ? `/escrow/offers/${targetId}/consent/challenge`
    : `/escrow/deals/${targetId}/consent/challenge`;
  const res = await apiClient.post<ConsentChallengeResponse>(endpoint);
  return res.data;
}

/**
 * Submit signed EIP-712 challenge to record agreement consent.
 */
export async function verifyConsentSignature(
  targetId: string,
  payload: ConsentVerifyRequest,
  isOfferId = false
): Promise<ConsentVerifyResponse> {
  const endpoint = isOfferId
    ? `/escrow/offers/${targetId}/consent/verify`
    : `/escrow/deals/${targetId}/consent/verify`;
  const res = await apiClient.post<ConsentVerifyResponse>(endpoint, payload);
  return res.data;
}

/**
 * Fetch contract-ready funding payload containing canonical agreement and dual EIP-712 consent proofs.
 * GET /api/v1/escrow/deals/{deal_id}/contract-payload
 */
export async function getContractFundingPayload(dealId: string): Promise<ContractFundingPayload> {
  const res = await apiClient.get<ContractFundingPayload>(`/escrow/deals/${dealId}/contract-payload`);
  return res.data;
}

// ─── V3 Amendment & Deadline Extension API Client Methods ────────────────────

export async function proposeAmendment(
  dealId: string,
  data: ProposeAmendmentRequest
): Promise<AgreementAmendment> {
  const res = await apiClient.post<AgreementAmendment>(`/escrow/deals/${dealId}/amendments/propose`, data);
  return res.data;
}

export async function requestAmendmentChallenge(
  dealId: string,
  version: number
): Promise<ConsentChallengeResponse> {
  const res = await apiClient.post<ConsentChallengeResponse>(
    `/escrow/deals/${dealId}/amendments/${version}/challenge`
  );
  return res.data;
}

export async function verifyAmendmentConsent(
  dealId: string,
  version: number,
  payload: ConsentVerifyRequest
): Promise<ConsentVerifyResponse> {
  const res = await apiClient.post<ConsentVerifyResponse>(
    `/escrow/deals/${dealId}/amendments/${version}/verify`,
    payload
  );
  return res.data;
}

export async function getAmendmentRegistrationPayload(
  dealId: string,
  version: number
): Promise<ContractRegistrationPayloadResponse> {
  const res = await apiClient.get<ContractRegistrationPayloadResponse>(
    `/escrow/deals/${dealId}/amendments/${version}/contract-payload`
  );
  return res.data;
}

export async function confirmAmendmentRegistration(
  dealId: string,
  version: number,
  txHash: string
): Promise<AgreementAmendment> {
  const res = await apiClient.post<AgreementAmendment>(
    `/escrow/deals/${dealId}/amendments/${version}/confirm`,
    undefined,
    { params: { tx_hash: txHash } }
  );
  return res.data;
}

export async function requestDeadlineExtensionChallenge(
  dealId: string,
  newDeadline: number | bigint | string
): Promise<ConsentChallengeResponse> {
  const validatedBig = parseUnixTimestamp(newDeadline, 'new_deadline', { allowZero: false });
  const wireDeadline = toJsonSafeUint256(validatedBig, 'new_deadline', { allowZero: false });
  const res = await apiClient.post<ConsentChallengeResponse>(
    `/escrow/deals/${dealId}/deadline-extension/challenge`,
    { new_deadline: wireDeadline }
  );
  return res.data;
}

export async function verifyDeadlineExtensionConsent(
  dealId: string,
  payload: ConsentVerifyRequest
): Promise<ConsentVerifyResponse> {
  const res = await apiClient.post<ConsentVerifyResponse>(
    `/escrow/deals/${dealId}/deadline-extension/verify`,
    payload
  );
  return res.data;
}

export async function getDeadlineExtensionPayload(
  dealId: string,
  newDeadline: number | bigint | string
): Promise<ContractDeadlineExtensionPayloadResponse> {
  const validatedBig = parseUnixTimestamp(newDeadline, 'new_deadline', { allowZero: false });
  const wireDeadline = toJsonSafeUint256(validatedBig, 'new_deadline', { allowZero: false });
  const res = await apiClient.get<ContractDeadlineExtensionPayloadResponse>(
    `/escrow/deals/${dealId}/deadline-extension/contract-payload`,
    { params: { new_deadline: wireDeadline } }
  );
  return res.data;
}

export async function confirmDeadlineExtension(
  dealId: string,
  newDeadline: number | bigint | string,
  txHash: string
): Promise<DeadlineExtension> {
  const validatedBig = parseUnixTimestamp(newDeadline, 'new_deadline', { allowZero: false });
  const wireDeadline = toJsonSafeUint256(validatedBig, 'new_deadline', { allowZero: false });
  const res = await apiClient.post<DeadlineExtension>(
    `/escrow/deals/${dealId}/deadline-extension/confirm`,
    undefined,
    { params: { new_deadline: wireDeadline, tx_hash: txHash } }
  );
  return res.data;
}

export async function getAgreementHistory(dealId: string): Promise<AgreementLifecycleHistory> {
  const res = await apiClient.get<AgreementLifecycleHistory>(`/escrow/deals/${dealId}/history`);
  return res.data;
}

// ─── EIP-712 Domain & BigInt-Safe Payload Validation ─────────────────────────

export interface TrustedConsentDomainSpec {
  contractVersion: EscrowContractVersion;
  expectedChainId: number;
  expectedVerifyingContract: string;
}

export interface ResolveTrustedConsentDomainInput {
  contractVersion?: EscrowContractVersion | string | null;
  dealContractAddress?: string | null;
  requireDealContractAddress?: boolean;
  chainId?: number | null;
  currency?: string | null;
  tokenAddress?: string | null;
  tokenRegistryV3Address?: string | null;
  hasTokenRegistryResponse?: boolean;
  envOverride?: EnvSource;
}

/**
 * Derive an independently trusted EIP-712 domain expectation from persisted deal metadata,
 * authoritative asset/version routing, and local chain-scoped contract configuration.
 * NEVER takes expectations from the untrusted consent challenge being verified.
 */
export function resolveTrustedConsentDomain(
  input: ResolveTrustedConsentDomainInput
): TrustedConsentDomainSpec {
  const expectedChainId = input.chainId ?? getConfiguredDefaultChainId(input.envOverride);
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(expectedChainId)) {
    throw new Error(
      `Unsupported chain ID "${expectedChainId}". Supported networks: ${SUPPORTED_CHAIN_IDS.join(', ')}.`
    );
  }

  const contractVersion = resolveAuthoritativeContractVersion({
    currency: input.currency,
    tokenAddress: input.tokenAddress,
    dealContractVersion: input.contractVersion,
    chainId: expectedChainId,
    tokenRegistryV3Address: input.tokenRegistryV3Address,
    hasTokenRegistryResponse: input.hasTokenRegistryResponse,
    envOverride: input.envOverride,
  });

  const configured = resolveEscrowContractConfig(contractVersion, expectedChainId, input.envOverride);

  const hasDealAddress =
    input.dealContractAddress !== undefined &&
    input.dealContractAddress !== null &&
    String(input.dealContractAddress).trim() !== '';

  if (input.requireDealContractAddress && !hasDealAddress) {
    throw new Error(
      `Persisted ${contractVersion.toUpperCase()} deal is missing contract_address on chain ${expectedChainId}. Cannot trust EIP-712 verifyingContract.`
    );
  }

  if (hasDealAddress) {
    const rawDealAddr = String(input.dealContractAddress).trim();
    if (!isAddress(rawDealAddr) || getAddress(rawDealAddr).toLowerCase() === ZERO_ADDRESS.toLowerCase()) {
      throw new Error(`Invalid persisted deal contract address "${rawDealAddr}".`);
    }
    const checksumDealAddr = getAddress(rawDealAddr);
    if (checksumDealAddr.toLowerCase() !== configured.address.toLowerCase()) {
      throw new Error(
        `Persisted deal contract address (${checksumDealAddr}) does not match configured ${contractVersion.toUpperCase()} contract (${configured.address}) on chain ${expectedChainId}.`
      );
    }
  }

  if (contractVersion === 'v3' && input.tokenRegistryV3Address) {
    if (
      !isAddress(input.tokenRegistryV3Address) ||
      getAddress(input.tokenRegistryV3Address).toLowerCase() !== configured.address.toLowerCase()
    ) {
      throw new Error(
        `Backend token registry V3 address (${input.tokenRegistryV3Address}) does not match configured V3 contract (${configured.address}) on chain ${expectedChainId}.`
      );
    }
  }

  return {
    contractVersion,
    expectedChainId,
    expectedVerifyingContract: configured.address,
  };
}

export interface ConsentValidationOptions {
  expectedChainId?: number;
  contractVersion?: EscrowContractVersion;
  requireExplicitVersion?: boolean;
  requireConfiguredContract?: boolean;
  envOverride?: EnvSource;
  expectedSigner?: string;
  expectedOfferId?: string;
  expectedDealId?: string;
  expectedAgreementHash?: string;
  expectedAgreementVersion?: number;
  expectedChainDealId?: number | string | bigint;
  rejectExpired?: boolean;
  nowSeconds?: number;
}

/**
 * Validates EIP-712 challenge domain parameters against local escrow contract configuration
 * (V1/V2 version "1" or V3 version "3") and verifies that the connected wallet network matches
 * before presenting the MetaMask signature request.
 */
export function validateConsentDomain(
  domain: ConsentChallengeResponse['domain'],
  connectedChainId?: number | null,
  expectedContractAddress?: string,
  options: ConsentValidationOptions = {}
): void {
  if (!domain) {
    throw new Error('Invalid consent challenge: domain object is missing.');
  }
  if (domain.name !== 'CipherTrade') {
    throw new Error(`Untrusted consent domain name "${domain.name}". Expected "CipherTrade".`);
  }
  if (options.requireExplicitVersion && !options.contractVersion) {
    throw new Error('Contract version is required for EIP-712 consent domain verification.');
  }

  const domainVersion = String(domain.version ?? '');
  if (options.contractVersion === 'v3' && domainVersion !== '3') {
    throw new Error(`Unsupported V3 consent domain version "${domainVersion}". Expected "3".`);
  }
  if ((options.contractVersion === 'v1' || options.contractVersion === 'v2') && domainVersion !== '1') {
    throw new Error(`Unsupported consent domain version "${domainVersion}". Expected "1".`);
  }
  if (domainVersion !== '1' && domainVersion !== '3') {
    throw new Error(`Unsupported consent domain version "${domainVersion}". Expected "1" or "3".`);
  }

  const domainChainId = parseSafeJsInt(domain.chainId, 'domain.chainId', { allowZero: false });
  if (domainVersion === '3') {
    if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(domainChainId)) {
      throw new Error(
        `Consent challenge chain ID (${domainChainId}) is not a supported escrow network (${SUPPORTED_CHAIN_IDS.join(', ')}).`
      );
    }
    if (options.expectedChainId !== undefined && domainChainId !== options.expectedChainId) {
      throw new Error(
        `Consent challenge chain ID (${domainChainId}) does not match expected deal network (${options.expectedChainId}).`
      );
    }
  } else if (options.expectedChainId !== undefined && domainChainId !== options.expectedChainId) {
    throw new Error(
      `Consent challenge chain ID (${domain.chainId}) does not match expected escrow network (${options.expectedChainId}).`
    );
  }

  if (!domain.verifyingContract || !isAddress(domain.verifyingContract)) {
    throw new Error(
      `Invalid consent challenge verifyingContract "${domain.verifyingContract}".`
    );
  }
  const challengeContract = getAddress(domain.verifyingContract);
  if (challengeContract.toLowerCase() === ZERO_ADDRESS.toLowerCase()) {
    throw new Error('Consent challenge verifyingContract cannot be the zero address.');
  }

  if (expectedContractAddress !== undefined) {
    if (!expectedContractAddress || !isAddress(expectedContractAddress)) {
      throw new Error(`Invalid expected escrow contract address "${expectedContractAddress}".`);
    }
    const expectedNormalized = getAddress(expectedContractAddress);
    if (challengeContract.toLowerCase() !== expectedNormalized.toLowerCase()) {
      throw new Error(
        `Consent challenge contract address (${domain.verifyingContract}) does not match expected contract (${expectedContractAddress}).`
      );
    }
  }

  if (domainVersion === '1') {
    const expectedNetwork = options.expectedChainId ?? CHAIN_ID_ANVIL;
    if (domainChainId !== expectedNetwork) {
      throw new Error(
        `Consent challenge chain ID (${domain.chainId}) does not match expected escrow network (${expectedNetwork}).`
      );
    }

    const configuredV1 = resolveConfiguredContractAddress('v1', expectedNetwork, options.envOverride);
    const configuredV2 = resolveConfiguredContractAddress('v2', expectedNetwork, options.envOverride);
    const configuredV3 = resolveConfiguredContractAddress('v3', expectedNetwork, options.envOverride);

    if (configuredV3 && challengeContract.toLowerCase() === configuredV3.toLowerCase()) {
      throw new Error(
        `Consent challenge uses V1/V2 domain version "1" against V3 contract (${configuredV3}). Potential version downgrade detected.`
      );
    }

    if (options.contractVersion === 'v1') {
      if (!configuredV1) {
        throw new Error(`CipherTradeEscrowV1 is not configured for chain ${expectedNetwork}.`);
      }
      if (configuredV2 && challengeContract.toLowerCase() === configuredV2.toLowerCase()) {
        throw new Error('V1 consent challenge cannot target V2 contract address.');
      }
      if (challengeContract.toLowerCase() !== configuredV1.toLowerCase()) {
        throw new Error(
          `Consent challenge contract address (${domain.verifyingContract}) does not match configured V1 contract (${configuredV1}).`
        );
      }
    } else if (options.contractVersion === 'v2') {
      if (configuredV1 && challengeContract.toLowerCase() === configuredV1.toLowerCase()) {
        throw new Error('V2 consent challenge cannot target V1 contract address.');
      }
      if (!configuredV2) {
        if (options.requireConfiguredContract || !expectedContractAddress) {
          throw new Error(`CipherTradeEscrowV2 is not configured for chain ${expectedNetwork}.`);
        }
      } else if (challengeContract.toLowerCase() !== configuredV2.toLowerCase()) {
        throw new Error(
          `Consent challenge contract address (${domain.verifyingContract}) does not match configured V2 contract (${configuredV2}).`
        );
      }
    } else {
      // Legacy omitted-version V1/V2 path
      const allowedContracts = [
        ...(configuredV1 ? [configuredV1.toLowerCase()] : []),
        ...(configuredV2 ? [configuredV2.toLowerCase()] : []),
        ...(options.envOverride ? [] : [ESCROW_CONTRACT_ADDRESS.toLowerCase()]),
        ...(options.envOverride || !ESCROW_V2_CONTRACT_ADDRESS
          ? []
          : [ESCROW_V2_CONTRACT_ADDRESS.toLowerCase()]),
      ];
      const uniqueAllowed = Array.from(new Set(allowedContracts));
      if (expectedContractAddress) {
        if (configuredV2 && !uniqueAllowed.includes(challengeContract.toLowerCase())) {
          throw new Error(
            `Consent challenge contract address (${domain.verifyingContract}) does not match configured escrow contract.`
          );
        }
      } else if (!uniqueAllowed.includes(challengeContract.toLowerCase())) {
        throw new Error(
          `Consent challenge contract address (${domain.verifyingContract}) does not match configured escrow contract.`
        );
      }
    }

    if (
      connectedChainId !== undefined &&
      connectedChainId !== null &&
      Number(connectedChainId) !== expectedNetwork
    ) {
      throw new Error(
        `Connected wallet network (${connectedChainId}) does not match required escrow network (${expectedNetwork}).`
      );
    }
    return;
  }

  // V3 Domain (version === '3', supports configured multi-chain Anvil 31337 / Sepolia 11155111)
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(domainChainId)) {
    throw new Error(
      `Consent challenge chain ID (${domainChainId}) is not a supported escrow network (${SUPPORTED_CHAIN_IDS.join(', ')}).`
    );
  }
  if (options.expectedChainId !== undefined && domainChainId !== options.expectedChainId) {
    throw new Error(
      `Consent challenge chain ID (${domainChainId}) does not match expected deal network (${options.expectedChainId}).`
    );
  }

  const configuredV3 = resolveConfiguredContractAddress('v3', domainChainId, options.envOverride);
  const configuredV1 = resolveConfiguredContractAddress('v1', domainChainId, options.envOverride);
  const configuredV2 = resolveConfiguredContractAddress('v2', domainChainId, options.envOverride);

  // Fail closed: V3 domain validation ALWAYS requires local chain-scoped V3 configuration.
  if (!configuredV3 || !isAddress(configuredV3)) {
    throw new Error(
      `V3 escrow contract address is not configured for chain ${domainChainId}. Cannot trust EIP-712 verifyingContract.`
    );
  }
  if (configuredV1 && challengeContract.toLowerCase() === configuredV1.toLowerCase()) {
    throw new Error(
      `Consent challenge V3 domain cannot target V1 contract address (${configuredV1}).`
    );
  }
  if (configuredV2 && challengeContract.toLowerCase() === configuredV2.toLowerCase()) {
    throw new Error(
      `Consent challenge V3 domain cannot target V2 contract address (${configuredV2}).`
    );
  }
  if (challengeContract.toLowerCase() !== configuredV3.toLowerCase()) {
    throw new Error(
      `Consent challenge contract address (${domain.verifyingContract}) does not match configured V3 contract (${configuredV3}).`
    );
  }

  if (
    connectedChainId !== undefined &&
    connectedChainId !== null &&
    Number(connectedChainId) !== domainChainId
  ) {
    throw new Error(
      `Connected wallet network (${connectedChainId}) does not match challenge escrow network (${domainChainId}).`
    );
  }
}

function assertExactEip712FieldList(
  actual: Eip712TypedField[] | undefined,
  expected: readonly Eip712TypedField[],
  typeName: string
): void {
  if (!Array.isArray(actual) || actual.length !== expected.length) {
    throw new Error(
      `Invalid ${typeName} EIP-712 types definition: expected ${expected.length} fields, got ${actual?.length ?? 0}.`
    );
  }
  for (let i = 0; i < expected.length; i++) {
    if (actual[i].name !== expected[i].name || actual[i].type !== expected[i].type) {
      throw new Error(
        `Invalid ${typeName} EIP-712 field at position ${i}: expected ${expected[i].name}:${expected[i].type}, got ${actual[i].name}:${actual[i].type}.`
      );
    }
  }
}

function assertBytes32Hex(val: unknown, fieldName: string): string {
  if (typeof val !== 'string' || !/^0x[0-9a-fA-F]{64}$/.test(val)) {
    throw new Error(`Invalid ${fieldName}: expected 0x + 64 hex bytes32 string.`);
  }
  return val;
}

function assertEthereumAddress(val: unknown, fieldName: string): string {
  if (typeof val !== 'string' || !isAddress(val)) {
    throw new Error(`Invalid ${fieldName}: must be a valid Ethereum address.`);
  }
  return getAddress(val);
}

/**
 * Validate a complete EIP-712 challenge payload (domain, types, primaryType, and BigInt-safe uint256 message values)
 * before handing it to MetaMask/ethers signer.signTypedData().
 * Returns a sanitized typed-data bundle without renaming or reordering fields.
 */
export function validateAndPrepareConsentChallenge(
  challenge: ConsentChallengeResponse,
  connectedChainId?: number | null,
  expectedContractAddress?: string,
  options: ConsentValidationOptions = {}
): {
  domain: ConsentChallengeResponse['domain'];
  types: Record<string, Eip712TypedField[]>;
  primaryType: string;
  message: Record<string, unknown>;
} {
  if (!challenge || typeof challenge !== 'object') {
    throw new Error('Invalid consent challenge payload.');
  }

  validateConsentDomain(challenge.domain, connectedChainId, expectedContractAddress, options);

  const primaryType = challenge.primary_type;
  const msg = challenge.message;
  if (!msg || typeof msg !== 'object') {
    throw new Error('Invalid consent challenge: message object is missing.');
  }

  const deadlineBig = parseUnixTimestamp(msg.deadline, 'deadline', { allowZero: false });
  if (options.rejectExpired) {
    const nowBig = BigInt(options.nowSeconds ?? Math.floor(Date.now() / 1000));
    if (deadlineBig <= nowBig) {
      throw new Error(
        `Consent challenge has expired (deadline ${deadlineBig.toString()} <= ${nowBig.toString()}). Please request a fresh challenge.`
      );
    }
  }

  const normalizedMsgSigner = assertEthereumAddress(msg.signer, 'signer');
  if (options.expectedSigner) {
    const expSigner = assertEthereumAddress(options.expectedSigner, 'expectedSigner');
    if (normalizedMsgSigner.toLowerCase() !== expSigner.toLowerCase()) {
      throw new Error(
        `Consent challenge signer (${normalizedMsgSigner}) does not match active wallet (${expSigner}).`
      );
    }
  }
  if (options.expectedAgreementHash) {
    const msgHash = assertBytes32Hex(msg.agreementHash, 'agreementHash');
    const expHash = assertBytes32Hex(options.expectedAgreementHash, 'expectedAgreementHash');
    if (msgHash.toLowerCase() !== expHash.toLowerCase()) {
      throw new Error(
        `Consent challenge agreementHash (${msgHash}) does not match expected agreement (${expHash}).`
      );
    }
  }

  const domainVersion = String(challenge.domain.version);

  if (domainVersion === '3' && primaryType === 'AgreementConsent') {
    assertExactEip712FieldList(
      challenge.types?.AgreementConsent,
      V3_AGREEMENT_CONSENT_FIELDS,
      'V3 AgreementConsent'
    );

    const agVersionBig = parseExactUint256(msg.agreementVersion, 'agreementVersion', { allowZero: false });
    if (
      options.expectedAgreementVersion !== undefined &&
      agVersionBig !== BigInt(options.expectedAgreementVersion)
    ) {
      throw new Error(
        `Consent challenge agreementVersion (${agVersionBig.toString()}) does not match expected version (${options.expectedAgreementVersion}).`
      );
    }
    if (options.expectedOfferId !== undefined && String(msg.offerId ?? '') !== options.expectedOfferId) {
      throw new Error(
        `Consent challenge offerId (${String(msg.offerId)}) does not match expected offerId (${options.expectedOfferId}).`
      );
    }
    if (options.expectedDealId !== undefined && String(msg.dealId ?? '') !== options.expectedDealId) {
      throw new Error(
        `Consent challenge dealId (${String(msg.dealId)}) does not match expected dealId (${options.expectedDealId}).`
      );
    }

    const sanitizedMsg: Record<string, unknown> = {
      ...msg,
      agreementHash: assertBytes32Hex(msg.agreementHash, 'agreementHash'),
      previousAgreementHash: assertBytes32Hex(msg.previousAgreementHash, 'previousAgreementHash'),
      agreementVersion: toJsonSafeUint256(agVersionBig, 'agreementVersion', { allowZero: false }),
      offerId: String(msg.offerId ?? ''),
      dealId: String(msg.dealId ?? ''),
      buyer: assertEthereumAddress(msg.buyer, 'buyer'),
      seller: assertEthereumAddress(msg.seller, 'seller'),
      token: assertEthereumAddress(msg.token, 'token'),
      amount: toJsonSafeUint256(msg.amount, 'amount', { allowZero: false, alwaysString: true }),
      feeBps: toJsonSafeUint256(msg.feeBps, 'feeBps', { allowZero: true, max: 500n }),
      treasury: assertEthereumAddress(msg.treasury, 'treasury'),
      deliveryDeadline: toJsonSafeUint256(
        parseUnixTimestamp(msg.deliveryDeadline, 'deliveryDeadline', { allowZero: false }),
        'deliveryDeadline',
        { allowZero: false }
      ),
      partyRole: String(msg.partyRole ?? ''),
      signer: normalizedMsgSigner,
      nonce: String(msg.nonce ?? ''),
      deadline: toJsonSafeUint256(deadlineBig, 'deadline', { allowZero: false }),
    };

    return {
      domain: { ...challenge.domain },
      types: { AgreementConsent: [...challenge.types.AgreementConsent] },
      primaryType,
      message: sanitizedMsg,
    };
  }

  if (primaryType === 'DeadlineExtension') {
    if (domainVersion !== '3') {
      throw new Error(`DeadlineExtension requires V3 EIP-712 domain version "3", got "${domainVersion}".`);
    }
    assertExactEip712FieldList(
      challenge.types?.DeadlineExtension,
      V3_DEADLINE_EXTENSION_FIELDS,
      'DeadlineExtension'
    );

    const chainDealIdBig = parseExactUint256(msg.chainDealId, 'chainDealId', { allowZero: true });
    if (
      options.expectedChainDealId !== undefined &&
      chainDealIdBig !== parseExactUint256(options.expectedChainDealId, 'expectedChainDealId', { allowZero: true })
    ) {
      throw new Error(
        `DeadlineExtension chainDealId (${chainDealIdBig.toString()}) does not match expected deal ID (${String(options.expectedChainDealId)}).`
      );
    }

    const currentDl = parseUnixTimestamp(msg.currentDeadline, 'currentDeadline', { allowZero: true });
    const newDl = parseUnixTimestamp(msg.newDeadline, 'newDeadline', { allowZero: false });
    if (newDl <= currentDl) {
      throw new Error(
        `newDeadline (${newDl.toString()}) must be strictly later than currentDeadline (${currentDl.toString()}).`
      );
    }

    const sanitizedMsg: Record<string, unknown> = {
      ...msg,
      chainDealId: toJsonSafeUint256(chainDealIdBig, 'chainDealId', { allowZero: true }),
      dealUuidHash: assertBytes32Hex(msg.dealUuidHash, 'dealUuidHash'),
      agreementHash: assertBytes32Hex(msg.agreementHash, 'agreementHash'),
      buyer: assertEthereumAddress(msg.buyer, 'buyer'),
      seller: assertEthereumAddress(msg.seller, 'seller'),
      currentDeadline: toJsonSafeUint256(currentDl, 'currentDeadline', { allowZero: true }),
      newDeadline: toJsonSafeUint256(newDl, 'newDeadline', { allowZero: false }),
      partyRole: String(msg.partyRole ?? ''),
      signer: normalizedMsgSigner,
      nonce: String(msg.nonce ?? ''),
      deadline: toJsonSafeUint256(deadlineBig, 'deadline', { allowZero: false }),
    };

    return {
      domain: { ...challenge.domain },
      types: { DeadlineExtension: [...challenge.types.DeadlineExtension] },
      primaryType,
      message: sanitizedMsg,
    };
  }

  // V1/V2 AgreementConsent validation (supports both backend 11-field and test 7-field mocks cleanly)
  if (!Array.isArray(challenge.types?.AgreementConsent) || challenge.types.AgreementConsent.length === 0) {
    throw new Error('Invalid AgreementConsent EIP-712 types definition.');
  }
  if (options.expectedOfferId !== undefined && 'offerId' in msg && String(msg.offerId ?? '') !== options.expectedOfferId) {
    throw new Error(`Consent challenge offerId (${String(msg.offerId)}) does not match expected offerId (${options.expectedOfferId}).`);
  }
  if (options.expectedDealId !== undefined && 'dealId' in msg && String(msg.dealId ?? '') !== options.expectedDealId) {
    throw new Error(`Consent challenge dealId (${String(msg.dealId)}) does not match expected dealId (${options.expectedDealId}).`);
  }

  const sanitizedMsg: Record<string, unknown> = {
    ...msg,
    agreementHash: assertBytes32Hex(msg.agreementHash, 'agreementHash'),
    signer: normalizedMsgSigner,
    deadline: toJsonSafeUint256(deadlineBig, 'deadline', { allowZero: false }),
  };

  if ('amount' in msg && msg.amount !== undefined) {
    sanitizedMsg.amount = toJsonSafeUint256(msg.amount, 'amount', { allowZero: false, alwaysString: true });
  }
  if ('deliveryDeadline' in msg && msg.deliveryDeadline !== undefined) {
    sanitizedMsg.deliveryDeadline = toJsonSafeUint256(
      parseUnixTimestamp(msg.deliveryDeadline, 'deliveryDeadline', { allowZero: false }),
      'deliveryDeadline',
      { allowZero: false }
    );
  }
  if ('buyer' in msg && msg.buyer !== undefined) {
    sanitizedMsg.buyer = assertEthereumAddress(msg.buyer, 'buyer');
  }
  if ('seller' in msg && msg.seller !== undefined) {
    sanitizedMsg.seller = assertEthereumAddress(msg.seller, 'seller');
  }

  return {
    domain: { ...challenge.domain },
    types: { AgreementConsent: [...challenge.types.AgreementConsent] },
    primaryType: primaryType || 'AgreementConsent',
    message: sanitizedMsg,
  };
}

// ─── Exact Deadline & Modal Lifecycle Synchronization Helpers ────────────────

export function getExactDealDeadlineBigInt(deal: Pick<EscrowDeal, 'deadline_ts' | 'deadline_ts_exact'>): bigint | null {
  if (deal.deadline_ts_exact) {
    return parseUnixTimestamp(deal.deadline_ts_exact, 'deadline_ts', { allowZero: true });
  }
  if (deal.deadline_ts !== null && deal.deadline_ts !== undefined) {
    return parseUnixTimestamp(deal.deadline_ts, 'deadline_ts', { allowZero: true });
  }
  return null;
}

export function isUnixDeadlinePassed(
  nowSeconds: number,
  deal: Pick<EscrowDeal, 'deadline_ts' | 'deadline_ts_exact'>
): boolean {
  const exact = getExactDealDeadlineBigInt(deal);
  if (exact === null) return false;
  return BigInt(Math.floor(nowSeconds)) > exact;
}

export function formatDealDeadlineDisplay(
  deal: Pick<EscrowDeal, 'deadline_ts' | 'deadline_ts_exact'>,
  mode: 'locale' | 'date' = 'locale'
): string {
  const exact = getExactDealDeadlineBigInt(deal);
  if (exact === null) return 'Unavailable';
  if (exact > 8_640_000_000_000n) {
    return `Unix ${exact.toString()}`;
  }
  const d = new Date(Number(exact) * 1000);
  if (Number.isNaN(d.getTime())) {
    return `Unix ${exact.toString()}`;
  }
  return mode === 'date' ? d.toLocaleDateString() : d.toLocaleString();
}

export interface TransactionModalSyncState {
  wasOpen: boolean;
  prevDealId: string | null;
  prevDeadlineExact: string | null;
}

export interface TransactionModalSyncAction {
  mode: 'closed' | 'open_or_deal_changed' | 'same_deal_refresh' | 'noop';
  resetTabAndMessages: boolean;
  refreshClock: boolean;
  updateDefaultDeadlines: boolean;
  nextState: TransactionModalSyncState;
}

/**
 * Pure transition planner for TransactionDetailModal effect synchronization:
 * - Reopening or switching to a different deal ID refreshes clock, resets tab/banners, and initializes deadlines.
 * - Updating the currently open deal ID (e.g. via onDealUpdated sync/amendment/extension) preserves activeTab and actionSuccess.
 */
export function evaluateTransactionModalSync(
  prev: TransactionModalSyncState,
  open: boolean,
  deal: EscrowDeal | null
): TransactionModalSyncAction {
  if (!open) {
    return {
      mode: 'closed',
      resetTabAndMessages: false,
      refreshClock: false,
      updateDefaultDeadlines: false,
      nextState: {
        wasOpen: false,
        prevDealId: prev.prevDealId,
        prevDeadlineExact: prev.prevDeadlineExact,
      },
    };
  }

  const nextDealId = deal?.id ?? null;
  const nextDeadlineExact = deal ? (getExactDealDeadlineBigInt(deal)?.toString() ?? null) : null;

  if (!prev.wasOpen || nextDealId !== prev.prevDealId) {
    return {
      mode: 'open_or_deal_changed',
      resetTabAndMessages: true,
      refreshClock: true,
      updateDefaultDeadlines: Boolean(deal),
      nextState: {
        wasOpen: true,
        prevDealId: nextDealId,
        prevDeadlineExact: nextDeadlineExact,
      },
    };
  }

  if (deal) {
    return {
      mode: 'same_deal_refresh',
      resetTabAndMessages: false,
      refreshClock: true,
      updateDefaultDeadlines: nextDeadlineExact !== prev.prevDeadlineExact,
      nextState: {
        wasOpen: true,
        prevDealId: nextDealId,
        prevDeadlineExact: nextDeadlineExact,
      },
    };
  }

  return {
    mode: 'noop',
    resetTabAndMessages: false,
    refreshClock: false,
    updateDefaultDeadlines: false,
    nextState: prev,
  };
}
