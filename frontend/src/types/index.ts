export type UserRole = 'buyer' | 'seller';
export type OfferStatus = 'pending' | 'accepted' | 'rejected' | 'withdrawn';
export type RequirementStatus = 'active' | 'closed' | 'cancelled';
export type EscrowState =
  | 'FUNDED'
  | 'CONFIRMED'
  | 'RELEASED'
  | 'REFUNDED'
  | 'CANCELLED'
  | 'DISPUTED'
  | 'RESOLVED';

export interface User {
  id: string;
  email: string;
  display_name: string;
  primary_role: UserRole;
  wallet_address: string | null;
  is_active: boolean;
  created_at: string;
}

export interface UserPublic {
  id: string;
  display_name: string;
  primary_role: UserRole;
  wallet_address?: string | null;
  created_at: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
}

export interface LoginRequest {
  email: string;
  password: string;
}

export interface UserCreate {
  email: string;
  display_name: string;
  primary_role: UserRole;
  password: string;
}

export interface Requirement {
  id: string;
  buyer_id: string;
  title: string;
  description: string;
  category: string;
  keywords: string | null;
  budget_min: number | null;
  budget_max: number | null;
  currency?: string;
  token_address?: string | null;
  token_decimals?: number | null;
  chain_id?: number | null;
  budget_min_base_units?: string | null;
  budget_max_base_units?: string | null;
  status: RequirementStatus;
  created_at: string;
  updated_at: string;
}

export interface RequirementCreate {
  title: string;
  description: string;
  category: string;
  keywords?: string;
  budget_min?: number;
  budget_max?: number;
  currency?: string;
  token_address?: string | null;
  token_decimals?: number | null;
}

export interface PaginatedRequirements {
  items: Requirement[];
  total: number;
  page: number;
  page_size: number;
}

export interface Offer {
  id: string;
  requirement_id: string;
  seller_id: string;
  price_eth: number;
  currency?: string;
  token_address?: string | null;
  token_decimals?: number;
  chain_id?: number | null;
  price_base_units?: string | null;
  delivery_deadline: number;
  terms: string;
  status: OfferStatus;
  created_at: string;
  updated_at: string;
}

export interface OfferCreate {
  requirement_id: string;
  price_eth?: number;
  amount?: number;
  price?: number;
  currency?: string;
  token_address?: string | null;
  token_decimals?: number | null;
  delivery_deadline: number;
  terms: string;
}

export interface PaginatedOffers {
  items: Offer[];
  total: number;
  page: number;
  page_size: number;
}

export interface Conversation {
  id: string;
  initiator_id: string;
  recipient_id: string;
  offer_id: string | null;
  created_at: string;
}

export type EscrowContractVersion = 'v1' | 'v2' | 'v3';

export interface DealContractIdentity {
  contract_address?: string | null;
  contract_version?: EscrowContractVersion | string | null;
  chain_id?: number | null;
}

export interface EscrowDeal {
  id: string;
  offer_id: string;
  buyer_id: string;
  seller_id: string;
  chain_deal_id: number | null;
  chain_deal_id_exact?: string | null;
  fund_tx_hash: string | null;
  amount_eth: number;
  chain_id?: number | null;
  token_address?: string | null;
  token_symbol?: string | null;
  token_decimals?: number | null;
  amount_base_units?: string | null;
  fee_bps?: number | null;
  treasury_address?: string | null;
  agreement_version?: number | null;
  previous_agreement_hash?: string | null;
  deadline_ts: number | null;
  deadline_ts_exact?: string | null;
  agreement_hash: string | null;
  on_chain_state: EscrowState | null;
  contract_address?: string | null;
  contract_version?: EscrowContractVersion | string | null;
  created_at: string;
  updated_at: string;
}

export interface EscrowTransaction extends EscrowDeal {
  requirement_title?: string | null;
  requirement_category?: string | null;
  offer_terms?: string | null;
  buyer_display_name?: string | null;
  buyer_wallet_address?: string | null;
  seller_display_name?: string | null;
  seller_wallet_address?: string | null;
}

export interface PaginatedEscrowDeals {
  items: EscrowTransaction[];
  total: number;
  page: number;
  page_size: number;
}

export interface EscrowToken {
  chain_id: number;
  token_address: string;
  symbol: string;
  name: string;
  decimals: number;
  token_type: 'native' | 'erc20' | string;
  is_native: boolean;
  is_enabled: boolean;
  operator_funding_permitted: boolean;
  on_chain_allowed: boolean;
  is_funding_permitted: boolean;
  can_fund: boolean;
  trust_level: string;
  verification_failure_reason: string | null;
  verified_at: number | null;
}

export interface EscrowTokenListResponse {
  chain_id: number;
  v3_contract_address: string | null;
  tokens: EscrowToken[];
}

export interface AgreementAmendment {
  id: string;
  deal_id: string;
  agreement_version: number;
  previous_agreement_hash: string;
  agreement_hash: string;
  token_address: string;
  token_symbol: string;
  token_decimals: number;
  amount_base_units: string;
  amount_eth: number;
  fee_bps: number;
  treasury_address: string;
  delivery_deadline: number;
  chain_id: number;
  contract_address: string;
  contract_version: string;
  status: string;
  registration_tx_hash: string | null;
  registered_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProposeAmendmentRequest {
  token_address?: string | null;
  currency?: string | null;
  token_decimals?: number | null;
  amount?: string | null;
  amount_base_units?: string | null;
  delivery_deadline?: number | null;
}

export interface DeadlineExtension {
  id: string;
  deal_id: string;
  chain_deal_id: number;
  deal_uuid_hash: string;
  agreement_hash: string;
  old_deadline: number;
  new_deadline: number;
  chain_id: number;
  contract_address: string;
  status: string;
  extension_tx_hash: string | null;
  executed_at: string;
  created_at: string;
}

export interface AgreementLifecycleHistory {
  deal_id: string;
  current_version: number;
  current_agreement_hash: string;
  original_funding_agreement_hash: string | null;
  current_deadline: number;
  amendments: AgreementAmendment[];
  deadline_extensions: DeadlineExtension[];
}

export interface EscrowDealDisplayModel {
  id: string;
  contractVersion: EscrowContractVersion | string | null;
  contractAddress: string | null;
  chainId: number | null;
  chainDealIdExact: string | null;
  deadlineTsExact: string | null;
  tokenSymbol: string;
  tokenAddress: string | null;
  tokenDecimals: number | null;
  amountBaseUnits: string | null;
  formattedAmount: string;
  feeBps: number | null;
  formattedFeePercent: string | null;
  formattedFeeAmount: string | null;
  formattedNetSellerAmount: string | null;
  treasuryAddress: string | null;
  agreementVersion: number | null;
  previousAgreementHash: string | null;
  agreementHash: string | null;
}

export interface ApiError {
  detail: string;
}

export interface PaginationParams {
  page?: number;
  page_size?: number;
  q?: string;
  category?: string;
}

// SIWE (EIP-4361) Wallet Ownership Verification
export interface WalletChallengeRequest {
  wallet_address: string;
}

export interface WalletChallengeResponse {
  message: string;
  nonce: string;
  expires_at: string;
}

export interface WalletVerifyRequest {
  message: string;
  signature: string;
}

export interface WalletVerifyResponse {
  success: boolean;
  wallet_address: string;
  user: User;
}
