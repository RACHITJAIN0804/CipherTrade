import {
  Contract,
  Interface,
  type ContractRunner,
  type JsonRpcSigner,
  formatEther,
  getAddress,
  isAddress,
  keccak256,
  parseEther,
  toUtf8Bytes,
} from 'ethers';
import {
  CHAIN_ID_ANVIL,
  ERC20_ABI,
  ESCROW_ABI,
  ESCROW_CONTRACT_ADDRESS,
  ESCROW_V2_ABI,
  ESCROW_V2_CONTRACT_ADDRESS,
  ESCROW_V3_ABI,
  SUPPORTED_CHAIN_IDS,
  ZERO_ADDRESS,
  getContractAbiForVersion,
  resolveConfiguredContractAddress,
  sanitizeRpcUrlForDisplay,
  type EnvSource,
} from '../config/contracts.ts';
import {
  ETH_SENTINEL_ADDRESS,
  formatTokenUnitsExact,
  parseExactUint256,
  parseUnixTimestamp,
} from '../utils/numeric.ts';
import type { DealContractIdentity, EscrowContractVersion } from '../types/index.ts';

/**
 * On-chain lifecycle states defined across V1, V2, and V3 contracts:
 * enum State { FUNDED, CONFIRMED, RELEASED, REFUNDED, CANCELLED, DISPUTED, RESOLVED }
 */
export const OnChainEscrowState = {
  FUNDED: 0,
  CONFIRMED: 1,
  RELEASED: 2,
  REFUNDED: 3,
  CANCELLED: 4,
  DISPUTED: 5,
  RESOLVED: 6,
} as const;

export type OnChainEscrowState = (typeof OnChainEscrowState)[keyof typeof OnChainEscrowState];

export const ON_CHAIN_STATE_NAMES: Record<number, string> = {
  0: 'FUNDED',
  1: 'CONFIRMED',
  2: 'RELEASED',
  3: 'REFUNDED',
  4: 'CANCELLED',
  5: 'DISPUTED',
  6: 'RESOLVED',
};

/**
 * Representation of the on-chain Deal struct returned by getDeal() (V1, V2, or V3).
 */
export interface OnChainDeal {
  dealId: number;
  buyer: string;
  seller: string;
  amount: bigint;
  amountEth: string;
  deadline: bigint;
  deadlineDate: Date;
  agreementHash: string;
  state: OnChainEscrowState;
  stateName: string;
  fundsWithdrawn: boolean;
  // V3 extensions
  contractVersion?: EscrowContractVersion;
  dealUuidHash?: string;
  token?: string;
  feeBps?: bigint;
  treasury?: string;
}

// ─── V1 (Legacy) Types ───────────────────────────────────────────────────────

export interface FundDealParams {
  sellerAddress: string;
  deadlineTs: number;
  agreementHash: string;
  amountEth: string | number;
  signer: JsonRpcSigner;
  onTxSubmitted?: (txHash: string) => void;
}

export interface FundDealResult {
  txHash: string;
  chainDealId: number;
  blockNumber: number;
  buyer: string;
  seller: string;
  amountEth: string;
  deadlineTs: number;
  agreementHash: string;
  gasUsed?: bigint;
}

// ─── V2 / V3 Dual-Consent Types ──────────────────────────────────────────────

export interface CommercialAgreementPayload {
  agreementHash: string;
  offerId: string;
  dealId: string;
  buyer: string;
  seller: string;
  amount: string;
  deliveryDeadline: number;
}

export interface CommercialAgreementV3Payload {
  agreementHash: string;
  previousAgreementHash: string;
  agreementVersion: number;
  offerId: string;
  dealId: string;
  buyer: string;
  seller: string;
  token: string;
  amount: string;
  feeBps: number;
  treasury: string;
  deliveryDeadline: number | string;
}

export interface PartyConsentProofPayload {
  nonce: string;
  deadline: number | string;
  signature: string;
}

export interface ContractFundingPayload {
  deal_id: string;
  agreement: CommercialAgreementPayload | CommercialAgreementV3Payload;
  buyerConsent: PartyConsentProofPayload;
  sellerConsent: PartyConsentProofPayload;
  contract_address: string | null;
  contract_version?: EscrowContractVersion | string | null;
}

export interface FundDealWithConsentResult {
  txHash: string;
  chainDealId: number;
  blockNumber: number;
  buyer: string;
  seller: string;
  amountWei: bigint;
  amountEth: string;
  agreementHash: string;
  dealUuid: string;
  gasUsed?: bigint;
  contractAddress: string;
  tokenAddress?: string;
  agreementVersion?: number;
}

export interface Erc20FundingReadiness {
  tokenAddress: string;
  ownerAddress: string;
  spenderAddress: string;
  balance: bigint;
  allowance: bigint;
  requiredAmount: bigint;
  hasSufficientBalance: boolean;
  needsApproval: boolean;
  needsZeroReset: boolean;
}

export interface EnsureAllowanceResult {
  approved: boolean;
  resetTxHash: string | null;
  approveTxHash: string | null;
  finalAllowance: bigint;
}

export function isV3AgreementPayload(
  agreement: CommercialAgreementPayload | CommercialAgreementV3Payload
): agreement is CommercialAgreementV3Payload {
  return 'token' in agreement && 'feeBps' in agreement && 'treasury' in agreement;
}

// ─── Contract Instantiation Helpers ──────────────────────────────────────────

export function getEscrowContract(
  runner: ContractRunner,
  contractAddress: string = ESCROW_CONTRACT_ADDRESS
): Contract {
  return new Contract(contractAddress, ESCROW_ABI, runner);
}

export function getEscrowV2Contract(
  runner: ContractRunner,
  contractAddress?: string
): Contract {
  const addr = contractAddress ?? ESCROW_V2_CONTRACT_ADDRESS;
  if (!addr || !isAddress(addr)) {
    throw new Error(
      'CipherTradeEscrowV2 contract address is not configured. ' +
        'Set VITE_ESCROW_V2_CONTRACT_ADDRESS in your .env file after deployment.'
    );
  }
  return new Contract(addr, ESCROW_V2_ABI, runner);
}

export function getEscrowV3Contract(
  runner: ContractRunner,
  contractAddress?: string,
  chainId: number = CHAIN_ID_ANVIL,
  envOverride?: EnvSource
): Contract {
  const addr = contractAddress ?? resolveConfiguredContractAddress('v3', chainId, envOverride);
  if (!addr || !isAddress(addr) || getAddress(addr).toLowerCase() === ZERO_ADDRESS.toLowerCase()) {
    throw new Error(
      `CipherTradeEscrowV3 contract address is not configured for chain ${chainId}. ` +
        'Set VITE_ESCROW_V3_CONTRACT_ADDRESS or VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS.'
    );
  }
  return new Contract(getAddress(addr), getContractAbiForVersion('v3'), runner);
}

export function getErc20Contract(tokenAddress: string, runner: ContractRunner): Contract {
  if (!tokenAddress || !isAddress(tokenAddress)) {
    throw new Error(`Invalid ERC-20 token address: "${tokenAddress}".`);
  }
  const addr = getAddress(tokenAddress);
  if (addr.toLowerCase() === ETH_SENTINEL_ADDRESS.toLowerCase()) {
    throw new Error('Cannot create ERC-20 contract instance for native ETH sentinel address.');
  }
  return new Contract(addr, ERC20_ABI, runner);
}

/**
 * Query nextDealId from the requested escrow contract version.
 */
export async function getNextDealId(
  runner: ContractRunner,
  contractAddress: string = ESCROW_CONTRACT_ADDRESS,
  version: EscrowContractVersion = 'v1',
  chainId: number = CHAIN_ID_ANVIL,
  envOverride?: EnvSource
): Promise<bigint> {
  const contract =
    version === 'v3'
      ? getEscrowV3Contract(runner, contractAddress, chainId, envOverride)
      : version === 'v2'
        ? getEscrowV2Contract(runner, contractAddress)
        : getEscrowContract(runner, contractAddress);
  const nextId = await contract.nextDealId();
  return BigInt(nextId);
}

export async function getOnChainDeal(
  dealId: number | bigint,
  runner: ContractRunner,
  contractAddress: string = ESCROW_CONTRACT_ADDRESS
): Promise<OnChainDeal> {
  const contract = getEscrowContract(runner, contractAddress);
  const raw = await contract.getDeal(dealId);

  const buyer = getAddress(raw[0] || raw.buyer);
  const seller = getAddress(raw[1] || raw.seller);
  const amount = BigInt(raw[2] ?? raw.amount);
  const deadline = BigInt(raw[3] ?? raw.deadline);
  const agreementHash = String(raw[4] || raw.agreementHash);
  const stateNum = Number(raw[5] !== undefined ? raw[5] : raw.state);
  const fundsWithdrawn = Boolean(raw[6] !== undefined ? raw[6] : raw.fundsWithdrawn);

  return {
    dealId: Number(dealId),
    buyer,
    seller,
    amount,
    amountEth: formatEther(amount),
    deadline,
    deadlineDate: new Date(Number(deadline) * 1000),
    agreementHash,
    state: stateNum as OnChainEscrowState,
    stateName: ON_CHAIN_STATE_NAMES[stateNum] ?? 'UNKNOWN',
    fundsWithdrawn,
    contractVersion: 'v1',
  };
}

export async function getOnChainDealV2(
  dealId: number | bigint,
  runner: ContractRunner,
  contractAddress?: string
): Promise<OnChainDeal> {
  const contract = getEscrowV2Contract(runner, contractAddress);
  const raw = await contract.getDeal(dealId);

  const buyer = getAddress(raw[0] || raw.buyer);
  const seller = getAddress(raw[1] || raw.seller);
  const amount = BigInt(raw[2] ?? raw.amount);
  const deadline = BigInt(raw[3] ?? raw.deadline);
  const agreementHash = String(raw[4] || raw.agreementHash);
  const stateNum = Number(raw[6] !== undefined ? raw[6] : raw.state);
  const fundsWithdrawn = Boolean(raw[7] !== undefined ? raw[7] : raw.fundsWithdrawn);

  return {
    dealId: Number(dealId),
    buyer,
    seller,
    amount,
    amountEth: formatEther(amount),
    deadline,
    deadlineDate: new Date(Number(deadline) * 1000),
    agreementHash,
    state: stateNum as OnChainEscrowState,
    stateName: ON_CHAIN_STATE_NAMES[stateNum] ?? 'UNKNOWN',
    fundsWithdrawn,
    contractVersion: 'v2',
  };
}

/**
 * Fetch and format on-chain V3 DealV3 struct returned by CipherTradeEscrowV3.getDeal(chainDealId).
 * Struct layout:
 * [dealUuidHash, buyer, seller, token, amount, feeBps, treasury, deadline, state, fundsWithdrawn, agreementHash]
 */
export async function getOnChainDealV3(
  dealId: number | bigint,
  runner: ContractRunner,
  contractAddress?: string,
  chainId: number = CHAIN_ID_ANVIL,
  decimals = 18,
  envOverride?: EnvSource
): Promise<OnChainDeal> {
  const contract = getEscrowV3Contract(runner, contractAddress, chainId, envOverride);
  const raw = await contract.getDeal(dealId);

  const dealUuidHash = String(raw.dealUuidHash ?? raw[0]);
  const buyer = getAddress(raw.buyer ?? raw[1]);
  const seller = getAddress(raw.seller ?? raw[2]);
  const token = getAddress(raw.token ?? raw[3]);
  const amount = BigInt(raw.amount ?? raw[4]);
  const feeBps = BigInt(raw.feeBps ?? raw[5]);
  const treasury = getAddress(raw.treasury ?? raw[6]);
  const deadline = BigInt(raw.deadline ?? raw[7]);
  const stateNum = Number(raw.state !== undefined ? raw.state : raw[8]);
  const fundsWithdrawn = Boolean(raw.fundsWithdrawn !== undefined ? raw.fundsWithdrawn : raw[9]);
  const agreementHash = String(raw.agreementHash ?? raw[10]);

  return {
    dealId: Number(dealId),
    buyer,
    seller,
    amount,
    amountEth: formatTokenUnitsExact(amount, decimals),
    deadline,
    deadlineDate: new Date(Number(deadline) * 1000),
    agreementHash,
    state: stateNum as OnChainEscrowState,
    stateName: ON_CHAIN_STATE_NAMES[stateNum] ?? 'UNKNOWN',
    fundsWithdrawn,
    contractVersion: 'v3',
    dealUuidHash,
    token,
    feeBps,
    treasury,
  };
}

export async function getAuthorizedAgreementV3(
  dealUuid: string,
  runner: ContractRunner,
  contractAddress?: string,
  chainId: number = CHAIN_ID_ANVIL,
  envOverride?: EnvSource
) {
  const contract = getEscrowV3Contract(runner, contractAddress, chainId, envOverride);
  const dealUuidHash = keccak256(toUtf8Bytes(dealUuid));
  const raw = await contract.getAuthorizedAgreement(dealUuidHash);
  return {
    version: BigInt(raw.version ?? raw[0]),
    agreementHash: String(raw.agreementHash ?? raw[1]),
    previousAgreementHash: String(raw.previousAgreementHash ?? raw[2]),
    offerId: String(raw.offerId ?? raw[3]),
    buyer: String(raw.buyer ?? raw[4]),
    seller: String(raw.seller ?? raw[5]),
    token: String(raw.token ?? raw[6]),
    amount: BigInt(raw.amount ?? raw[7]),
    feeBps: BigInt(raw.feeBps ?? raw[8]),
    treasury: String(raw.treasury ?? raw[9]),
    deliveryDeadline: BigInt(raw.deliveryDeadline ?? raw[10]),
  };
}

// ─── V1 Agreement Hash & Legacy Funding ──────────────────────────────────────

export function generateAgreementHash(
  offerId: string,
  terms: string,
  priceEth: number | string,
  deadlineTs: number
): string {
  const payload = JSON.stringify({
    offerId,
    terms: terms.trim(),
    priceEth: String(priceEth),
    deadlineTs,
  });
  return keccak256(toUtf8Bytes(payload));
}

export function validateFundDealParams(params: FundDealParams, buyerAddress: string): void {
  if (!params.signer) {
    throw new Error('A valid connected wallet signer is required to fund an escrow deal.');
  }
  if (!params.sellerAddress || !isAddress(params.sellerAddress)) {
    throw new Error('Invalid seller wallet address. Must be a valid 20-byte Ethereum address.');
  }

  const normalizedSeller = getAddress(params.sellerAddress);
  const normalizedBuyer = getAddress(buyerAddress);
  if (normalizedSeller.toLowerCase() === normalizedBuyer.toLowerCase()) {
    throw new Error('Buyer and seller wallet addresses cannot be identical (SelfDeal not allowed).');
  }

  const currentTs = Math.floor(Date.now() / 1000);
  if (!params.deadlineTs || params.deadlineTs <= currentTs) {
    throw new Error(
      `Delivery deadline (${params.deadlineTs}) must be in the future (current time: ${currentTs}).`
    );
  }

  if (!params.agreementHash || !/^0x[0-9a-fA-F]{64}$/.test(params.agreementHash)) {
    throw new Error(
      'Invalid agreement hash. Must be a 32-byte hex string (0x followed by 64 hex characters).'
    );
  }

  const amountStr = String(params.amountEth).trim();
  if (!amountStr || isNaN(Number(amountStr)) || Number(amountStr) <= 0) {
    throw new Error('Escrow amount must be a positive number greater than 0.');
  }

  try {
    const wei = parseEther(amountStr);
    if (wei <= 0n) {
      throw new Error('Parsed escrow amount in Wei must be greater than zero.');
    }
  } catch (err: unknown) {
    throw new Error(`Failed to parse ETH amount "${amountStr}": ${(err as Error).message}`);
  }
}

export async function fundEscrowDeal(
  params: FundDealParams,
  contractAddress: string = ESCROW_CONTRACT_ADDRESS
): Promise<FundDealResult> {
  const buyerAddress = await params.signer.getAddress();
  validateFundDealParams(params, buyerAddress);

  const contract = getEscrowContract(params.signer, contractAddress);
  const sellerChecksum = getAddress(params.sellerAddress);
  const amountWei = parseEther(String(params.amountEth).trim());

  const tx = await contract.fundDeal(
    sellerChecksum,
    BigInt(params.deadlineTs),
    params.agreementHash,
    { value: amountWei }
  );

  if (params.onTxSubmitted && tx.hash) {
    params.onTxSubmitted(tx.hash);
  }

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(
      `Transaction failed or reverted on-chain. Status: ${receipt?.status}, Hash: ${receipt?.hash}`
    );
  }

  const chainDealId = extractEventDealId(receipt.logs, contract, 'DealFunded', 0);
  if (chainDealId === null) {
    throw new Error(
      `Transaction confirmed (${receipt.hash}) but DealFunded event could not be found in logs.`
    );
  }

  return {
    txHash: receipt.hash,
    chainDealId,
    blockNumber: receipt.blockNumber,
    buyer: buyerAddress,
    seller: sellerChecksum,
    amountEth: formatEther(amountWei),
    deadlineTs: params.deadlineTs,
    agreementHash: params.agreementHash,
    gasUsed: receipt.gasUsed,
  };
}

function extractEventDealId(
  logs: readonly { topics: readonly string[]; data: string }[],
  contract: Contract,
  eventName: string,
  argIndex: number
): number | null {
  for (const log of logs) {
    try {
      const parsed = contract.interface.parseLog({
        topics: log.topics as string[],
        data: log.data,
      });
      if (parsed && parsed.name === eventName) {
        const val = parsed.args.chainDealId ?? parsed.args.dealId ?? parsed.args[argIndex];
        const num = Number(val);
        if (!Number.isNaN(num)) return num;
      }
    } catch {
      // Log belongs to a different contract or interface
    }
  }
  return null;
}

// ─── V2 / V3 Payload Validation ──────────────────────────────────────────────

function validateConsentProofs(
  buyerConsent: PartyConsentProofPayload,
  sellerConsent: PartyConsentProofPayload
): void {
  const currentTs = BigInt(Math.floor(Date.now() / 1000));
  for (const [role, proof] of [['buyer', buyerConsent], ['seller', sellerConsent]] as const) {
    if (!proof || typeof proof !== 'object') {
      throw new Error(`Missing ${role} consent proof.`);
    }
    if (!proof.nonce || !/^[0-9a-fA-F]{64}$/.test(proof.nonce)) {
      throw new Error(`Invalid nonce in ${role} consent proof.`);
    }
    const deadlineBig = parseUnixTimestamp(proof.deadline, `${role} consent deadline`, { allowZero: false });
    if (deadlineBig < currentTs) {
      throw new Error(
        `${role.charAt(0).toUpperCase() + role.slice(1)} consent proof has expired ` +
          `(deadline: ${deadlineBig.toString()}, current: ${currentTs.toString()}). Please re-sign consent.`
      );
    }
    if (!proof.signature || !/^0x[0-9a-fA-F]{130}$/.test(proof.signature)) {
      throw new Error(`Invalid signature in ${role} consent proof. Must be 0x + 130 hex chars.`);
    }
  }
}

export function validateContractFundingPayload(
  payload: ContractFundingPayload,
  buyerAddress: string,
  requiredChainId: number = CHAIN_ID_ANVIL,
  envOverride?: EnvSource
): void {
  const versionLower = payload.contract_version ? String(payload.contract_version).toLowerCase() : null;
  if (versionLower === 'v3' || isV3AgreementPayload(payload.agreement)) {
    validateV3ContractFundingPayload(payload, buyerAddress, requiredChainId, envOverride);
    return;
  }

  const configuredV2 = resolveConfiguredContractAddress('v2', requiredChainId, envOverride);
  const configuredV1 = resolveConfiguredContractAddress('v1', requiredChainId, envOverride);

  if (!payload.contract_address || !isAddress(payload.contract_address)) {
    throw new Error(
      'Invalid or missing V2 contract address in backend payload. ' +
        'The backend returned a configuration error (503). ' +
        'Ensure ESCROW_V2_CONTRACT_ADDRESS is set in the backend environment.'
    );
  }

  if (configuredV1 && payload.contract_address.toLowerCase() === configuredV1.toLowerCase()) {
    throw new Error(
      'V2 funding cannot use V1 contract address. Potential contract address confusion detected.'
    );
  }

  if (!configuredV2 || !isAddress(configuredV2)) {
    throw new Error(
      'CipherTradeEscrowV2 address is not configured in the frontend. ' +
        'Set VITE_ESCROW_V2_CONTRACT_ADDRESS in the frontend .env file.'
    );
  }

  if (getAddress(payload.contract_address).toLowerCase() !== getAddress(configuredV2).toLowerCase()) {
    throw new Error(
      `Backend contract address (${payload.contract_address}) does not match ` +
        `frontend configured V2 address (${configuredV2}). ` +
        'Addresses must match exactly. Check deployment configuration.'
    );
  }

  const { agreement, buyerConsent, sellerConsent } = payload;

  if (!agreement.agreementHash || !/^0x[0-9a-fA-F]{64}$/.test(agreement.agreementHash)) {
    throw new Error('Invalid agreementHash in payload. Must be 0x + 64 hex chars.');
  }
  if (!agreement.buyer || !isAddress(agreement.buyer)) {
    throw new Error('Invalid buyer address in agreement payload.');
  }
  if (!agreement.seller || !isAddress(agreement.seller)) {
    throw new Error('Invalid seller address in agreement payload.');
  }
  if (getAddress(agreement.buyer).toLowerCase() !== getAddress(buyerAddress).toLowerCase()) {
    throw new Error(
      `Connected wallet (${buyerAddress}) does not match the authorized buyer ` +
        `in the payload (${agreement.buyer}). Please switch to the buyer account in MetaMask.`
    );
  }

  parseExactUint256(agreement.amount, 'agreement.amount', { allowZero: false });
  parseUnixTimestamp(agreement.deliveryDeadline, 'agreement.deliveryDeadline', { allowZero: false });
  validateConsentProofs(buyerConsent, sellerConsent);
}

export function assertTrustedV3ContractAddress(
  contractAddress: string | null | undefined,
  chainId: number,
  envOverride?: EnvSource,
  dealIdentity?: DealContractIdentity | null
): string {
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(chainId)) {
    throw new Error(`Unsupported chain ID "${chainId}" for V3 contract operation.`);
  }

  if (dealIdentity) {
    if (
      dealIdentity.contract_version !== undefined &&
      dealIdentity.contract_version !== null &&
      String(dealIdentity.contract_version).trim() !== '' &&
      String(dealIdentity.contract_version).trim().toLowerCase() !== 'v3'
    ) {
      throw new Error(
        `V3 contract operation rejected: deal contract_version is "${dealIdentity.contract_version}", expected "v3".`
      );
    }
    if (dealIdentity.chain_id !== undefined && dealIdentity.chain_id !== null) {
      const idChain = Number(parseExactUint256(dealIdentity.chain_id, 'deal.chain_id', { allowZero: false }));
      if (idChain !== chainId) {
        throw new Error(`Chain mismatch: deal belongs to chain ${idChain}, cannot run on chain ${chainId}.`);
      }
    }
    if (
      dealIdentity.contract_address !== undefined &&
      dealIdentity.contract_address !== null &&
      String(dealIdentity.contract_address).trim() !== ''
    ) {
      const rawDealAddr = String(dealIdentity.contract_address).trim();
      if (!isAddress(rawDealAddr) || getAddress(rawDealAddr).toLowerCase() === ZERO_ADDRESS.toLowerCase()) {
        throw new Error(`Invalid persisted deal contract address "${rawDealAddr}".`);
      }
      if (
        contractAddress &&
        isAddress(contractAddress) &&
        getAddress(rawDealAddr).toLowerCase() !== getAddress(contractAddress).toLowerCase()
      ) {
        throw new Error(
          `Contract address mismatch: payload contract (${contractAddress}) differs from persisted deal contract (${rawDealAddr}).`
        );
      }
    }
  }

  if (!contractAddress || !isAddress(contractAddress)) {
    throw new Error('Invalid or missing V3 contract address.');
  }
  const targetChecksum = getAddress(contractAddress);
  if (targetChecksum.toLowerCase() === ZERO_ADDRESS.toLowerCase()) {
    throw new Error('V3 contract address cannot be the zero address.');
  }

  const resolvedV1 = resolveConfiguredContractAddress('v1', chainId, envOverride);
  const resolvedV2 = resolveConfiguredContractAddress('v2', chainId, envOverride);
  const resolvedV3 = resolveConfiguredContractAddress('v3', chainId, envOverride);

  if (resolvedV1 && targetChecksum.toLowerCase() === resolvedV1.toLowerCase()) {
    throw new Error('V3 operation cannot target the V1 contract address.');
  }
  if (resolvedV2 && targetChecksum.toLowerCase() === resolvedV2.toLowerCase()) {
    throw new Error('V3 operation cannot target the V2 contract address.');
  }
  if (!resolvedV3 || !isAddress(resolvedV3)) {
    throw new Error(
      `CipherTradeEscrowV3 contract address is not configured for chain ${chainId}.`
    );
  }
  const configuredChecksum = getAddress(resolvedV3);
  if (targetChecksum.toLowerCase() !== configuredChecksum.toLowerCase()) {
    throw new Error(
      `Contract address (${targetChecksum}) does not match configured V3 address (${configuredChecksum}) for chain ${chainId}.`
    );
  }

  return configuredChecksum;
}

export function validateV3ContractFundingPayload(
  payload: ContractFundingPayload,
  buyerAddress: string,
  requiredChainId: number = CHAIN_ID_ANVIL,
  envOverride?: EnvSource
): void {
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(requiredChainId)) {
    throw new Error(`Unsupported chain ID "${requiredChainId}" for V3 funding.`);
  }
  if (!payload.contract_address || !isAddress(payload.contract_address)) {
    throw new Error('Invalid or missing V3 contract address in backend payload.');
  }
  assertTrustedV3ContractAddress(
    payload.contract_address,
    requiredChainId,
    envOverride,
    payload.contract_version
      ? {
          contract_version: payload.contract_version,
          contract_address: payload.contract_address,
          chain_id: requiredChainId,
        }
      : undefined
  );

  if (!isV3AgreementPayload(payload.agreement)) {
    throw new Error('V3 funding payload must include CommercialAgreementV3 fields (token, feeBps, treasury).');
  }

  const { agreement, buyerConsent, sellerConsent } = payload;
  if (!agreement.agreementHash || !/^0x[0-9a-fA-F]{64}$/.test(agreement.agreementHash)) {
    throw new Error('Invalid V3 agreementHash in payload.');
  }
  if (!agreement.previousAgreementHash || !/^0x[0-9a-fA-F]{64}$/.test(agreement.previousAgreementHash)) {
    throw new Error('Invalid V3 previousAgreementHash in payload.');
  }
  if (!agreement.buyer || !isAddress(agreement.buyer)) {
    throw new Error('Invalid buyer address in V3 agreement payload.');
  }
  if (!agreement.seller || !isAddress(agreement.seller)) {
    throw new Error('Invalid seller address in V3 agreement payload.');
  }
  if (!agreement.token || !isAddress(agreement.token)) {
    throw new Error('Invalid token address in V3 agreement payload.');
  }
  if (!agreement.treasury || !isAddress(agreement.treasury) || agreement.treasury.toLowerCase() === ZERO_ADDRESS) {
    throw new Error('Invalid treasury address in V3 agreement payload.');
  }
  if (getAddress(agreement.buyer).toLowerCase() !== getAddress(buyerAddress).toLowerCase()) {
    throw new Error(
      `Connected wallet (${buyerAddress}) does not match the authorized buyer in the payload (${agreement.buyer}).`
    );
  }
  if (getAddress(agreement.buyer).toLowerCase() === getAddress(agreement.seller).toLowerCase()) {
    throw new Error('Buyer and seller addresses cannot be identical.');
  }

  parseExactUint256(agreement.agreementVersion, 'agreement.agreementVersion', { allowZero: false });
  parseExactUint256(agreement.amount, 'agreement.amount', { allowZero: false });
  parseExactUint256(agreement.feeBps, 'agreement.feeBps', { allowZero: true, max: 500n });
  parseUnixTimestamp(agreement.deliveryDeadline, 'agreement.deliveryDeadline', { allowZero: false });
  validateConsentProofs(buyerConsent, sellerConsent);
}

// ─── V2 Funding ──────────────────────────────────────────────────────────────

export async function fundEscrowDealWithConsent(
  payload: ContractFundingPayload,
  signer: JsonRpcSigner,
  onTxSubmitted?: (txHash: string) => void,
  options: { chainId?: number; envOverride?: EnvSource; tokenDecimals?: number } = {}
): Promise<FundDealWithConsentResult> {
  if (
    payload.contract_version === 'v3' ||
    isV3AgreementPayload(payload.agreement)
  ) {
    return fundEscrowDealV3WithConsent(payload, signer, {
      chainId: options.chainId ?? CHAIN_ID_ANVIL,
      tokenDecimals: options.tokenDecimals,
      onTxSubmitted,
      envOverride: options.envOverride,
    });
  }

  const buyerAddress = await signer.getAddress();
  const targetChainId = options.chainId ?? CHAIN_ID_ANVIL;
  await verifySignerChainId(signer, targetChainId);
  validateContractFundingPayload(payload, buyerAddress, targetChainId, options.envOverride);

  const { agreement, buyerConsent, sellerConsent } = payload;
  const contractAddress = getAddress(payload.contract_address!);
  const contract = getEscrowV2Contract(signer, contractAddress);

  const amountWei = parseExactUint256(agreement.amount, 'agreement.amount', { allowZero: false });
  const deliveryDeadlineBig = parseUnixTimestamp(agreement.deliveryDeadline, 'agreement.deliveryDeadline', {
    allowZero: false,
  });

  const agreementStruct = {
    agreementHash: agreement.agreementHash as `0x${string}`,
    offerId: agreement.offerId,
    dealId: agreement.dealId,
    buyer: getAddress(agreement.buyer),
    seller: getAddress(agreement.seller),
    amount: amountWei,
    deliveryDeadline: deliveryDeadlineBig,
  };

  const buyerConsentStruct = {
    nonce: buyerConsent.nonce,
    deadline: parseUnixTimestamp(buyerConsent.deadline, 'buyerConsent.deadline', { allowZero: false }),
    signature: buyerConsent.signature as `0x${string}`,
  };

  const sellerConsentStruct = {
    nonce: sellerConsent.nonce,
    deadline: parseUnixTimestamp(sellerConsent.deadline, 'sellerConsent.deadline', { allowZero: false }),
    signature: sellerConsent.signature as `0x${string}`,
  };

  const tx = await contract.fundDealWithConsent(
    agreementStruct,
    buyerConsentStruct,
    sellerConsentStruct,
    { value: amountWei }
  );

  if (onTxSubmitted && tx.hash) {
    onTxSubmitted(tx.hash);
  }

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(
      `fundDealWithConsent transaction failed or reverted on-chain. Status: ${receipt?.status}, Hash: ${receipt?.hash}`
    );
  }

  const chainDealId = extractEventDealId(receipt.logs, contract, 'DealFunded', 0);
  if (chainDealId === null) {
    throw new Error(
      `fundDealWithConsent confirmed (${receipt.hash}) but DealFunded event not found in logs.`
    );
  }

  return {
    txHash: receipt.hash,
    chainDealId,
    blockNumber: receipt.blockNumber,
    buyer: buyerAddress,
    seller: getAddress(agreement.seller),
    amountWei,
    amountEth: formatEther(amountWei),
    agreementHash: agreement.agreementHash,
    dealUuid: agreement.dealId,
    gasUsed: receipt.gasUsed,
    contractAddress,
  };
}

// ─── V3 ERC-20 Inspection, USDT Zero-Reset & V3 Funding ──────────────────────

async function verifySignerChainId(signer: JsonRpcSigner, expectedChainId: number): Promise<void> {
  if (!signer.provider) return;
  const network = await signer.provider.getNetwork();
  const actualChainId = Number(network.chainId);
  if (actualChainId !== expectedChainId) {
    throw new Error(
      `Connected wallet network (${actualChainId}) does not match expected chain (${expectedChainId}). ` +
        'Please switch networks in your wallet before continuing.'
    );
  }
}

export async function inspectErc20FundingReadiness(
  tokenAddress: string,
  ownerAddress: string,
  spenderAddress: string,
  requiredAmount: bigint | string,
  runner: ContractRunner
): Promise<Erc20FundingReadiness> {
  const required = parseExactUint256(requiredAmount, 'requiredAmount', { allowZero: false });
  const erc20 = getErc20Contract(tokenAddress, runner);
  const owner = getAddress(ownerAddress);
  const spender = getAddress(spenderAddress);

  const [rawBalance, rawAllowance] = await Promise.all([
    erc20.balanceOf(owner),
    erc20.allowance(owner, spender),
  ]);

  const balance = BigInt(rawBalance);
  const allowance = BigInt(rawAllowance);
  const needsApproval = allowance < required;
  const needsZeroReset = needsApproval && allowance > 0n;

  return {
    tokenAddress: getAddress(tokenAddress),
    ownerAddress: owner,
    spenderAddress: spender,
    balance,
    allowance,
    requiredAmount: required,
    hasSufficientBalance: balance >= required,
    needsApproval,
    needsZeroReset,
  };
}

/**
 * Ensure sufficient ERC-20 allowance for CipherTradeEscrowV3.
 * Handles USDT-style tokens that revert approve(spender, newAmount) when current allowance > 0
 * by sending approve(spender, 0) and awaiting confirmation before sending approve(spender, requiredAmount).
 */
export async function ensureErc20AllowanceWithUsdtReset(params: {
  tokenAddress: string;
  spenderAddress: string;
  requiredAmount: bigint | string;
  signer: JsonRpcSigner;
  expectedChainId?: number;
  forceZeroResetWhenNonZero?: boolean;
  onStatus?: (stage: 'checking' | 'reset_pending' | 'reset_confirmed' | 'approve_pending' | 'approve_confirmed', txHash?: string) => void;
}): Promise<EnsureAllowanceResult> {
  const {
    tokenAddress,
    spenderAddress,
    requiredAmount,
    signer,
    expectedChainId,
    forceZeroResetWhenNonZero = true,
    onStatus,
  } = params;

  if (!signer) {
    throw new Error('Wallet signer is required for ERC-20 token approval.');
  }
  if (expectedChainId !== undefined) {
    await verifySignerChainId(signer, expectedChainId);
  }

  const requiredBig = parseExactUint256(requiredAmount, 'requiredAmount', { allowZero: false });
  const owner = await signer.getAddress();
  const spender = getAddress(spenderAddress);
  const erc20 = getErc20Contract(tokenAddress, signer);

  onStatus?.('checking');
  const currentAllowance = BigInt(await erc20.allowance(owner, spender));
  if (currentAllowance >= requiredBig) {
    return {
      approved: false,
      resetTxHash: null,
      approveTxHash: null,
      finalAllowance: currentAllowance,
    };
  }

  let resetTxHash: string | null = null;
  if (currentAllowance > 0n && forceZeroResetWhenNonZero) {
    const resetTx = await erc20.approve(spender, 0n);
    onStatus?.('reset_pending', resetTx.hash);
    const resetReceipt = await resetTx.wait(1);
    if (!resetReceipt || resetReceipt.status !== 1) {
      throw new Error(
        `ERC-20 zero-allowance reset failed or reverted. Status: ${resetReceipt?.status}, Hash: ${resetReceipt?.hash}`
      );
    }
    resetTxHash = resetReceipt.hash;
    onStatus?.('reset_confirmed', resetTxHash ?? undefined);
  }

  const approveTx = await erc20.approve(spender, requiredBig);
  onStatus?.('approve_pending', approveTx.hash);
  const approveReceipt = await approveTx.wait(1);
  if (!approveReceipt || approveReceipt.status !== 1) {
    throw new Error(
      `ERC-20 token approval failed or reverted. Status: ${approveReceipt?.status}, Hash: ${approveReceipt?.hash}`
    );
  }

  onStatus?.('approve_confirmed', approveReceipt.hash);
  return {
    approved: true,
    resetTxHash,
    approveTxHash: approveReceipt.hash,
    finalAllowance: requiredBig,
  };
}

function buildV3AgreementStruct(agreement: CommercialAgreementV3Payload) {
  return {
    agreementHash: agreement.agreementHash as `0x${string}`,
    previousAgreementHash: agreement.previousAgreementHash as `0x${string}`,
    agreementVersion: parseExactUint256(agreement.agreementVersion, 'agreementVersion', { allowZero: false }),
    offerId: agreement.offerId,
    dealId: agreement.dealId,
    buyer: getAddress(agreement.buyer),
    seller: getAddress(agreement.seller),
    token: getAddress(agreement.token),
    amount: parseExactUint256(agreement.amount, 'amount', { allowZero: false }),
    feeBps: parseExactUint256(agreement.feeBps, 'feeBps', { allowZero: true, max: 500n }),
    treasury: getAddress(agreement.treasury),
    deliveryDeadline: parseUnixTimestamp(agreement.deliveryDeadline, 'deliveryDeadline', { allowZero: false }),
  };
}

function buildConsentProofStruct(proof: PartyConsentProofPayload, label: string) {
  return {
    nonce: proof.nonce,
    deadline: parseUnixTimestamp(proof.deadline, `${label}.deadline`, { allowZero: false }),
    signature: proof.signature as `0x${string}`,
  };
}

/**
 * Execute Path A: fundDealWithConsent(CommercialAgreementV3, PartyConsentProofV3, PartyConsentProofV3)
 * on CipherTradeEscrowV3. Sends msg.value only for Native ETH; sends zero native value for ERC-20.
 */
export async function fundEscrowDealV3WithConsent(
  payload: ContractFundingPayload,
  signer: JsonRpcSigner,
  options: {
    chainId?: number;
    tokenDecimals?: number;
    onTxSubmitted?: (txHash: string) => void;
    envOverride?: EnvSource;
  } = {}
): Promise<FundDealWithConsentResult> {
  const targetChainId = options.chainId ?? CHAIN_ID_ANVIL;
  const buyerAddress = await signer.getAddress();
  await verifySignerChainId(signer, targetChainId);
  validateV3ContractFundingPayload(payload, buyerAddress, targetChainId, options.envOverride);

  if (!isV3AgreementPayload(payload.agreement)) {
    throw new Error('Invalid V3 funding payload.');
  }

  const contractAddress = getAddress(payload.contract_address!);
  const contract = getEscrowV3Contract(signer, contractAddress, targetChainId, options.envOverride);

  const agreementStruct = buildV3AgreementStruct(payload.agreement);
  const buyerProofStruct = buildConsentProofStruct(payload.buyerConsent, 'buyerConsent');
  const sellerProofStruct = buildConsentProofStruct(payload.sellerConsent, 'sellerConsent');

  const isNativeEth = agreementStruct.token.toLowerCase() === ETH_SENTINEL_ADDRESS.toLowerCase();
  const tx = isNativeEth
    ? await contract.fundDealWithConsent(agreementStruct, buyerProofStruct, sellerProofStruct, {
        value: agreementStruct.amount,
      })
    : await contract.fundDealWithConsent(agreementStruct, buyerProofStruct, sellerProofStruct);

  if (options.onTxSubmitted && tx.hash) {
    options.onTxSubmitted(tx.hash);
  }

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(
      `V3 fundDealWithConsent transaction failed or reverted. Status: ${receipt?.status}, Hash: ${receipt?.hash}`
    );
  }

  const chainDealId = extractEventDealId(receipt.logs, contract, 'DealFunded', 0);
  if (chainDealId === null) {
    throw new Error(
      `V3 fundDealWithConsent confirmed (${receipt.hash}) but DealFunded event not found in logs.`
    );
  }

  const decs = options.tokenDecimals ?? (isNativeEth ? 18 : 6);
  return {
    txHash: receipt.hash,
    chainDealId,
    blockNumber: receipt.blockNumber,
    buyer: buyerAddress,
    seller: agreementStruct.seller,
    amountWei: agreementStruct.amount,
    amountEth: formatTokenUnitsExact(agreementStruct.amount, decs),
    agreementHash: agreementStruct.agreementHash,
    dealUuid: agreementStruct.dealId,
    gasUsed: receipt.gasUsed,
    contractAddress,
    tokenAddress: agreementStruct.token,
    agreementVersion: Number(agreementStruct.agreementVersion),
  };
}

/**
 * Execute V3 registerInitialAgreement(agreement, buyerProof, sellerProof) on-chain.
 */
export async function registerInitialAgreementV3(params: {
  payload: ContractFundingPayload;
  signer: JsonRpcSigner;
  chainId?: number;
  dealIdentity?: DealContractIdentity | null;
  onTxSubmitted?: (txHash: string) => void;
  envOverride?: EnvSource;
}): Promise<{ txHash: string; blockNumber: number }> {
  const { payload, signer, chainId = CHAIN_ID_ANVIL, dealIdentity, onTxSubmitted, envOverride } = params;
  const caller = await signer.getAddress();
  await verifySignerChainId(signer, chainId);
  validateV3ContractFundingPayload(payload, caller, chainId, envOverride);
  const trustedContract = assertTrustedV3ContractAddress(
    payload.contract_address,
    chainId,
    envOverride,
    dealIdentity
  );
  if (!isV3AgreementPayload(payload.agreement)) {
    throw new Error('registerInitialAgreement requires CommercialAgreementV3 payload.');
  }

  const contract = getEscrowV3Contract(signer, trustedContract, chainId, envOverride);
  const tx = await contract.registerInitialAgreement(
    buildV3AgreementStruct(payload.agreement),
    buildConsentProofStruct(payload.buyerConsent, 'buyerConsent'),
    buildConsentProofStruct(payload.sellerConsent, 'sellerConsent')
  );
  if (onTxSubmitted && tx.hash) onTxSubmitted(tx.hash);

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(`registerInitialAgreement reverted. Hash: ${receipt?.hash}`);
  }
  return { txHash: receipt.hash, blockNumber: receipt.blockNumber };
}

/**
 * Execute V3 registerAgreementAmendment(newAgreement, buyerProof, sellerProof) on-chain.
 */
export async function registerAgreementAmendmentV3(params: {
  agreement: CommercialAgreementV3Payload;
  buyerConsent: PartyConsentProofPayload;
  sellerConsent: PartyConsentProofPayload;
  contractAddress: string;
  chainId: number;
  signer: JsonRpcSigner;
  dealIdentity?: DealContractIdentity | null;
  onTxSubmitted?: (txHash: string) => void;
  envOverride?: EnvSource;
}): Promise<{ txHash: string; blockNumber: number }> {
  const {
    agreement,
    buyerConsent,
    sellerConsent,
    contractAddress,
    chainId,
    signer,
    dealIdentity,
    onTxSubmitted,
    envOverride,
  } = params;
  const trustedContract = assertTrustedV3ContractAddress(
    contractAddress,
    chainId,
    envOverride,
    dealIdentity
  );
  validateConsentProofs(buyerConsent, sellerConsent);
  await verifySignerChainId(signer, chainId);

  const contract = getEscrowV3Contract(signer, trustedContract, chainId, envOverride);
  const tx = await contract.registerAgreementAmendment(
    buildV3AgreementStruct(agreement),
    buildConsentProofStruct(buyerConsent, 'buyerConsent'),
    buildConsentProofStruct(sellerConsent, 'sellerConsent')
  );
  if (onTxSubmitted && tx.hash) onTxSubmitted(tx.hash);

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(`registerAgreementAmendment reverted. Hash: ${receipt?.hash}`);
  }
  return { txHash: receipt.hash, blockNumber: receipt.blockNumber };
}

/**
 * Execute Path B: fundRegisteredDeal(bytes32 dealUuidHash) on CipherTradeEscrowV3.
 */
export async function fundRegisteredDealV3(params: {
  dealId: string;
  contractAddress: string;
  chainId: number;
  tokenAddress: string;
  amountBaseUnits: string | bigint;
  signer: JsonRpcSigner;
  dealIdentity?: DealContractIdentity | null;
  onTxSubmitted?: (txHash: string) => void;
  envOverride?: EnvSource;
}): Promise<{ txHash: string; chainDealId: number; blockNumber: number }> {
  const {
    dealId,
    contractAddress,
    chainId,
    tokenAddress,
    amountBaseUnits,
    signer,
    dealIdentity,
    onTxSubmitted,
    envOverride,
  } = params;
  const trustedContract = assertTrustedV3ContractAddress(
    contractAddress,
    chainId,
    envOverride,
    dealIdentity
  );
  await verifySignerChainId(signer, chainId);

  const contract = getEscrowV3Contract(signer, trustedContract, chainId, envOverride);
  const dealUuidHash = keccak256(toUtf8Bytes(dealId));
  const amountBig = parseExactUint256(amountBaseUnits, 'amount_base_units', { allowZero: false });
  const isNative = getAddress(tokenAddress).toLowerCase() === ETH_SENTINEL_ADDRESS.toLowerCase();

  const tx = isNative
    ? await contract.fundRegisteredDeal(dealUuidHash, { value: amountBig })
    : await contract.fundRegisteredDeal(dealUuidHash);

  if (onTxSubmitted && tx.hash) onTxSubmitted(tx.hash);

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(`fundRegisteredDeal reverted. Hash: ${receipt?.hash}`);
  }

  const chainDealId = extractEventDealId(receipt.logs, contract, 'DealFunded', 0);
  if (chainDealId === null) {
    throw new Error(`fundRegisteredDeal confirmed (${receipt.hash}) but DealFunded event was not emitted.`);
  }
  return { txHash: receipt.hash, chainDealId, blockNumber: receipt.blockNumber };
}

/**
 * Execute V3 extendDeliveryDeadline(chainDealId, newDeadline, buyerProof, sellerProof) on-chain.
 */
export async function extendDeliveryDeadlineV3(params: {
  chainDealId: number | bigint | string;
  newDeadline: number | bigint | string;
  buyerProof: PartyConsentProofPayload;
  sellerProof: PartyConsentProofPayload;
  contractAddress: string;
  chainId: number;
  signer: JsonRpcSigner;
  dealIdentity?: DealContractIdentity | null;
  onTxSubmitted?: (txHash: string) => void;
  envOverride?: EnvSource;
}): Promise<{ txHash: string; blockNumber: number }> {
  const {
    chainDealId,
    newDeadline,
    buyerProof,
    sellerProof,
    contractAddress,
    chainId,
    signer,
    dealIdentity,
    onTxSubmitted,
    envOverride,
  } = params;
  const trustedContract = assertTrustedV3ContractAddress(
    contractAddress,
    chainId,
    envOverride,
    dealIdentity
  );
  validateConsentProofs(buyerProof, sellerProof);
  await verifySignerChainId(signer, chainId);

  const chainDealIdBig = parseExactUint256(chainDealId, 'chain_deal_id', { allowZero: true });
  const newDeadlineBig = parseUnixTimestamp(newDeadline, 'new_deadline', { allowZero: false });
  const contract = getEscrowV3Contract(signer, trustedContract, chainId, envOverride);
  const tx = await contract.extendDeliveryDeadline(
    chainDealIdBig,
    newDeadlineBig,
    buildConsentProofStruct(buyerProof, 'buyerProof'),
    buildConsentProofStruct(sellerProof, 'sellerProof')
  );
  if (onTxSubmitted && tx.hash) onTxSubmitted(tx.hash);

  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(`extendDeliveryDeadline reverted. Hash: ${receipt?.hash}`);
  }
  return { txHash: receipt.hash, blockNumber: receipt.blockNumber };
}

// ─── V3 Custom Error Decoding & Safe Error Formatting ────────────────────────

const v3ErrorInterface = new Interface(ESCROW_V3_ABI);

const V3_ERROR_MESSAGES: Record<string, string> = {
  TokenNotAllowed: 'The selected token is not allowlisted on the V3 escrow contract.',
  NativeValueNotAllowed: 'Native ETH value cannot be attached when funding an ERC-20 deal.',
  TransferAmountMismatch: 'ERC-20 token transfer received less than expected (fee-on-transfer tokens are unsupported).',
  AgreementAlreadyRegistered: 'Agreement terms for this deal UUID are already registered on-chain.',
  InitialAgreementNotRegistered: 'Initial v1 agreement must be registered on-chain before registering amendments or funding via Path B.',
  InvalidInitialAgreement: 'Initial v1 agreement requires agreementVersion=1 and zero previousAgreementHash.',
  InvalidAmendmentVersion: 'Amendment version does not increment sequentially from the registered on-chain version.',
  PreviousAgreementHashMismatch: 'Amendment previousAgreementHash does not match the current registered agreement hash.',
  CanonicalAgreementHashMismatch: 'Agreement terms hash does not match the canonical Solidity struct hash.',
  BuyerImmutable: 'Buyer address cannot be modified across agreement amendments.',
  SellerImmutable: 'Seller address cannot be modified across agreement amendments.',
  OfferImmutable: 'Offer ID cannot be modified across agreement amendments.',
  TokenImmutable: 'Deposit token cannot be modified across agreement amendments.',
  FeeBpsImmutable: 'Platform fee basis points cannot be modified across agreement amendments.',
  TreasuryImmutable: 'Treasury address cannot be modified across agreement amendments.',
  InvalidFeeBps: 'Fee basis points exceed maximum allowed protocol limit (5.00%).',
  DeadlineExpired: 'Delivery deadline has already expired.',
  SafeERC20FailedOperation: 'ERC-20 token transfer or approval failed. Check your token balance and allowance (reset allowance to 0 first for USDT).',
  SelfDeal: 'Cannot fund a deal where buyer and seller are the same wallet address.',
  ZeroAmount: 'Escrow amount must be greater than zero.',
  InvalidDeadline: 'The delivery deadline must be set in the future.',
  ConsentExpired: 'One or both consent signatures have expired. Please refresh consent.',
  NonceReplayed: 'A consent nonce has already been used. Please request a fresh challenge.',
  SignerMismatch: 'Signature signer does not match the authorized buyer or seller address.',
  DealAlreadyFunded: 'This deal UUID has already been funded on-chain.',
  AmountMismatch: 'Transaction ETH value does not match the agreed escrow amount.',
  InvalidSignatureLength: 'Consent signature length is invalid (must be 65 bytes).',
  InvalidSignatureS: 'Consent signature has high-s value (EIP-2 malleability rejected).',
  InvalidSignatureV: 'Consent signature has invalid v value (must be 27 or 28).',
  InvalidSignature: 'Cryptographic signature verification failed.',
  UnauthorizedCaller: 'Connected wallet is not authorized to submit this transaction.',
  Unauthorized: 'You are not authorized to perform this operation.',
  ZeroAddress: 'A required Ethereum address cannot be the zero address.',
  ReentrancyGuardReentrantCall: 'Transaction rejected due to reentrancy guard.',
  Reentrancy: 'Transaction rejected due to contract reentrancy guard.',
  TransferFailed: 'ETH transfer failed on-chain.',
  DeadlineNotReached: 'The delivery deadline has not elapsed yet. Cancellation is not allowed before the deadline.',
  AlreadyWithdrawn: 'Funds for this escrow deal have already been withdrawn or settled.',
  InvalidState: 'The escrow deal is not in an eligible state for this action.',
};

function scrubPotentialRpcSecrets(text: string): string {
  return text.replace(/https?:\/\/[^\s"'<>]+/gi, (match) => sanitizeRpcUrlForDisplay(match) || '[rpc-redacted]');
}

function extractRevertHexData(err: unknown): string | null {
  if (!err || typeof err !== 'object') return null;
  const obj = err as Record<string, unknown>;
  const candidates = [
    obj.data,
    (obj.error as Record<string, unknown> | undefined)?.data,
    ((obj.info as Record<string, unknown> | undefined)?.error as Record<string, unknown> | undefined)?.data,
  ];
  for (const c of candidates) {
    if (typeof c === 'string' && /^0x[0-9a-fA-F]{8,}$/.test(c)) {
      return c;
    }
  }
  return null;
}

/**
 * Format user-friendly error messages from V1/V2/V3 custom Solidity errors, ERC-20 errors, and MetaMask errors.
 */
export function formatContractError(err: unknown): string {
  if (!err) return 'An unknown blockchain error occurred.';
  const errorObj = err as Record<string, unknown>;

  if (
    errorObj.code === 4001 ||
    errorObj.code === 'ACTION_REJECTED' ||
    String(errorObj.message).toLowerCase().includes('user rejected')
  ) {
    return 'Transaction was rejected in MetaMask.';
  }

  if (
    errorObj.code === 'INSUFFICIENT_FUNDS' ||
    String(errorObj.message).toLowerCase().includes('insufficient funds')
  ) {
    return 'Insufficient funds in your wallet to cover the escrow amount and gas fee.';
  }

  const revertData = extractRevertHexData(err);
  if (revertData) {
    try {
      const parsed = v3ErrorInterface.parseError(revertData);
      if (parsed?.name && V3_ERROR_MESSAGES[parsed.name]) {
        return V3_ERROR_MESSAGES[parsed.name];
      }
      if (parsed?.name) {
        return `Contract reverted with ${parsed.name}.`;
      }
    } catch {
      // Fall back to string diagnostics
    }
  }

  const rawMsg = String(errorObj.reason || errorObj.shortMessage || errorObj.message || '');
  const lower = rawMsg.toLowerCase();

  if (lower.includes('transfer amount exceeds allowance') || lower.includes('insufficient allowance')) {
    return 'Insufficient ERC-20 token allowance. Please approve the V3 escrow contract (and reset allowance to 0 first for USDT).';
  }
  if (lower.includes('transfer amount exceeds balance') || lower.includes('exceeds balance')) {
    return 'Insufficient ERC-20 token balance in your wallet for this escrow deal.';
  }

  for (const [errorName, friendlyMsg] of Object.entries(V3_ERROR_MESSAGES)) {
    if (rawMsg.includes(errorName)) {
      return friendlyMsg;
    }
  }

  return scrubPotentialRpcSecrets(rawMsg) || 'Failed to complete transaction on the blockchain.';
}

// ─── Authoritative Version-Aware Lifecycle Contract Resolution ───────────────

export interface ResolvedLifecycleContract {
  contract: Contract;
  version: EscrowContractVersion;
  address: string;
  chainId: number;
}

export interface ResolveLifecycleOptions {
  chainId?: number;
  envOverride?: EnvSource;
}

/**
 * Resolve and validate the smart contract (V1, V2, or V3) for an escrow lifecycle operation.
 *
 * Rules:
 *  1. Missing contract identity is rejected.
 *  2. Unsupported contract versions are rejected (only 'v1', 'v2', and 'v3' allowed).
 *  3. Malformed contract addresses are rejected.
 *  4. Chain ID must be valid & match if specified in both identity and options.
 *  5. V1/V2/V3 deals route strictly to their corresponding configured address + ABI on that chain.
 *  6. V3/V2 deals never silently fall back to V1 under any circumstances.
 */
export function resolveLifecycleContract(
  runner: ContractRunner,
  contractIdentity?: string | DealContractIdentity | null,
  options: ResolveLifecycleOptions = {}
): ResolvedLifecycleContract {
  if (!contractIdentity) {
    throw new Error(
      'Missing contract identity for escrow deal. Neither contract version nor contract address was provided.'
    );
  }

  let rawVersion: string | null = null;
  let rawAddress: string | null = null;
  let identityChainId: number | null = null;

  if (typeof contractIdentity === 'string') {
    rawAddress = contractIdentity.trim();
  } else if (typeof contractIdentity === 'object') {
    if (contractIdentity.contract_version !== undefined && contractIdentity.contract_version !== null) {
      rawVersion = String(contractIdentity.contract_version).trim();
    }
    if (contractIdentity.contract_address !== undefined && contractIdentity.contract_address !== null) {
      rawAddress = String(contractIdentity.contract_address).trim();
    }
    if (contractIdentity.chain_id !== undefined && contractIdentity.chain_id !== null) {
      const parsedChain = parseExactUint256(contractIdentity.chain_id, 'chain_id', { allowZero: false });
      identityChainId = Number(parsedChain);
    }
  } else {
    throw new Error(
      'Invalid contract identity specification: expected a contract address string or identity object.'
    );
  }

  if (!rawVersion && !rawAddress) {
    throw new Error(
      'Missing contract identity for escrow deal. Neither contract version nor contract address was provided.'
    );
  }

  if (
    identityChainId !== null &&
    options.chainId !== undefined &&
    identityChainId !== options.chainId
  ) {
    throw new Error(
      `Chain mismatch: deal expects chain ${identityChainId}, but caller requested chain ${options.chainId}.`
    );
  }

  const effectiveChainId = options.chainId ?? identityChainId ?? CHAIN_ID_ANVIL;
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(effectiveChainId)) {
    throw new Error(
      `Unsupported chain ID "${effectiveChainId}". Supported networks: ${SUPPORTED_CHAIN_IDS.join(', ')}.`
    );
  }

  let normalizedVersion: EscrowContractVersion | null = null;
  if (rawVersion) {
    const vLower = rawVersion.toLowerCase();
    if (vLower === 'v1' || vLower === 'v2' || vLower === 'v3') {
      normalizedVersion = vLower;
    } else {
      throw new Error(
        `Unsupported contract version: "${rawVersion}". Only "v1", "v2", and "v3" are supported.`
      );
    }
  }

  let checksumAddress: string | null = null;
  if (rawAddress) {
    if (!isAddress(rawAddress)) {
      throw new Error(
        `Malformed contract address: "${rawAddress}". Must be a valid 20-byte hex Ethereum address.`
      );
    }
    checksumAddress = getAddress(rawAddress);
  }

  const env = options.envOverride;
  const v1ConfigAddress = resolveConfiguredContractAddress('v1', effectiveChainId, env);
  const v2ConfigAddress = resolveConfiguredContractAddress('v2', effectiveChainId, env);
  const v3ConfigAddress = resolveConfiguredContractAddress('v3', effectiveChainId, env);

  if (normalizedVersion === 'v3') {
    if (!checksumAddress) {
      throw new Error('Missing contract address for V3 deal. V3 deals must specify a verified contract_address.');
    }
    if (v1ConfigAddress && checksumAddress.toLowerCase() === v1ConfigAddress.toLowerCase()) {
      throw new Error(
        `Contract identity mismatch: V3 deal cannot target the V1 contract address (${v1ConfigAddress}). Potential contract confusion detected.`
      );
    }
    if (v2ConfigAddress && checksumAddress.toLowerCase() === v2ConfigAddress.toLowerCase()) {
      throw new Error(
        `Contract identity mismatch: V3 deal cannot target the V2 contract address (${v2ConfigAddress}). Potential contract confusion detected.`
      );
    }
    if (!v3ConfigAddress) {
      throw new Error(
        `CipherTradeEscrowV3 address is not configured for chain ${effectiveChainId}. ` +
          'Set VITE_ESCROW_V3_CONTRACT_ADDRESS or VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS.'
      );
    }
    if (checksumAddress.toLowerCase() !== v3ConfigAddress.toLowerCase()) {
      throw new Error(
        `V3 contract address mismatch: deal contract address (${checksumAddress}) does not match configured V3 address (${v3ConfigAddress}) on chain ${effectiveChainId}.`
      );
    }
    const contract = getEscrowV3Contract(runner, checksumAddress, effectiveChainId, env);
    return { contract, version: 'v3', address: checksumAddress, chainId: effectiveChainId };
  }

  if (normalizedVersion === 'v2') {
    if (!checksumAddress) {
      throw new Error('Missing contract address for V2 deal. V2 deals must specify a verified contract_address.');
    }
    if (v1ConfigAddress && checksumAddress.toLowerCase() === v1ConfigAddress.toLowerCase()) {
      throw new Error(
        `Contract identity mismatch: V2 deal cannot target the V1 contract address (${v1ConfigAddress}). Potential contract confusion detected.`
      );
    }
    if (v3ConfigAddress && checksumAddress.toLowerCase() === v3ConfigAddress.toLowerCase()) {
      throw new Error(
        `Contract identity mismatch: V2 deal cannot target the V3 contract address (${v3ConfigAddress}). Potential contract confusion detected.`
      );
    }
    if (!v2ConfigAddress) {
      throw new Error(
        'CipherTradeEscrowV2 address is not configured in the frontend. ' +
          'Set VITE_ESCROW_V2_CONTRACT_ADDRESS in your .env file after deployment.'
      );
    }
    if (checksumAddress.toLowerCase() !== v2ConfigAddress.toLowerCase()) {
      throw new Error(
        `V2 contract address mismatch: deal contract address (${checksumAddress}) does not match configured V2 address (${v2ConfigAddress}).`
      );
    }
    const abiV2 = getContractAbiForVersion('v2');
    return { contract: new Contract(checksumAddress, abiV2, runner), version: 'v2', address: checksumAddress, chainId: effectiveChainId };
  }

  if (normalizedVersion === 'v1') {
    if (checksumAddress) {
      if (v2ConfigAddress && checksumAddress.toLowerCase() === v2ConfigAddress.toLowerCase()) {
        throw new Error(
          `Contract identity mismatch: V1 deal cannot target the V2 contract address (${checksumAddress}). Potential contract confusion detected.`
        );
      }
      if (v3ConfigAddress && checksumAddress.toLowerCase() === v3ConfigAddress.toLowerCase()) {
        throw new Error(
          `Contract identity mismatch: V1 deal cannot target the V3 contract address (${checksumAddress}). Potential contract confusion detected.`
        );
      }
      if (!v1ConfigAddress || checksumAddress.toLowerCase() !== v1ConfigAddress.toLowerCase()) {
        throw new Error(
          `V1 contract address mismatch: deal contract address (${checksumAddress}) does not match configured V1 address (${v1ConfigAddress || 'not configured'}).`
        );
      }
    }
    if (!v1ConfigAddress) {
      throw new Error(`CipherTradeEscrowV1 address is not configured for chain ${effectiveChainId}.`);
    }
    const targetAddress = checksumAddress ?? v1ConfigAddress;
    const abiV1 = getContractAbiForVersion('v1');
    return { contract: new Contract(targetAddress, abiV1, runner), version: 'v1', address: targetAddress, chainId: effectiveChainId };
  }

  // Version omitted: deduce strictly from matching configured address on effectiveChainId
  if (checksumAddress) {
    if (v1ConfigAddress && checksumAddress.toLowerCase() === v1ConfigAddress.toLowerCase()) {
      const abiV1 = getContractAbiForVersion('v1');
      return { contract: new Contract(checksumAddress, abiV1, runner), version: 'v1', address: checksumAddress, chainId: effectiveChainId };
    }
    if (v2ConfigAddress && checksumAddress.toLowerCase() === v2ConfigAddress.toLowerCase()) {
      const abiV2 = getContractAbiForVersion('v2');
      return { contract: new Contract(checksumAddress, abiV2, runner), version: 'v2', address: checksumAddress, chainId: effectiveChainId };
    }
    if (v3ConfigAddress && checksumAddress.toLowerCase() === v3ConfigAddress.toLowerCase()) {
      const abiV3 = getContractAbiForVersion('v3');
      return { contract: new Contract(checksumAddress, abiV3, runner), version: 'v3', address: checksumAddress, chainId: effectiveChainId };
    }
    throw new Error(
      `Unknown or unconfigured contract address: "${checksumAddress}" on chain ${effectiveChainId}. ` +
        `Does not match configured V1 (${v1ConfigAddress || 'not configured'}), V2 (${v2ConfigAddress || 'not configured'}), or V3 (${v3ConfigAddress || 'not configured'}).`
    );
  }

  throw new Error(
    'Missing contract identity for escrow deal. Neither contract version nor contract address was provided.'
  );
}

// ─── Lifecycle Operations (V1, V2, V3 Unified Routing) ───────────────────────

async function executeLifecycleTx(
  signer: JsonRpcSigner,
  contractIdentity: string | DealContractIdentity | undefined,
  options: ResolveLifecycleOptions | undefined,
  actionName: string,
  invoke: (contract: Contract) => Promise<{ hash?: string; wait: (conf: number) => Promise<{ status?: number; hash: string } | null> }>
): Promise<string> {
  if (!signer) throw new Error('A connected wallet signer is required.');
  const resolved = resolveLifecycleContract(signer, contractIdentity, options);
  await verifySignerChainId(signer, resolved.chainId);
  const tx = await invoke(resolved.contract);
  const receipt = await tx.wait(1);
  if (!receipt || receipt.status !== 1) {
    throw new Error(`${actionName} transaction failed or reverted on-chain.`);
  }
  return receipt.hash;
}

export async function confirmDeliveryOnChain(
  chainDealId: number,
  signer: JsonRpcSigner,
  contractIdentity?: string | DealContractIdentity,
  options?: ResolveLifecycleOptions
): Promise<string> {
  if (chainDealId < 0) throw new Error('Invalid chain deal ID.');
  return executeLifecycleTx(signer, contractIdentity, options, 'confirmDelivery', (c) =>
    c.confirmDelivery(BigInt(chainDealId))
  );
}

export async function cancelExpiredOnChain(
  chainDealId: number,
  signer: JsonRpcSigner,
  contractIdentity?: string | DealContractIdentity,
  options?: ResolveLifecycleOptions
): Promise<string> {
  if (chainDealId < 0) throw new Error('Invalid chain deal ID.');
  return executeLifecycleTx(signer, contractIdentity, options, 'cancelExpired', (c) =>
    c.cancelExpired(BigInt(chainDealId))
  );
}

export async function withdrawPaymentOnChain(
  chainDealId: number,
  signer: JsonRpcSigner,
  contractIdentity?: string | DealContractIdentity,
  options?: ResolveLifecycleOptions
): Promise<string> {
  if (chainDealId < 0) throw new Error('Invalid chain deal ID.');
  return executeLifecycleTx(signer, contractIdentity, options, 'withdrawPayment', (c) =>
    c.withdrawPayment(BigInt(chainDealId))
  );
}

export async function refundBuyerOnChain(
  chainDealId: number,
  signer: JsonRpcSigner,
  contractIdentity?: string | DealContractIdentity,
  options?: ResolveLifecycleOptions
): Promise<string> {
  if (chainDealId < 0) throw new Error('Invalid chain deal ID.');
  return executeLifecycleTx(signer, contractIdentity, options, 'refundBuyer', (c) =>
    c.refundBuyer(BigInt(chainDealId))
  );
}

export async function raiseDisputeOnChain(
  chainDealId: number,
  signer: JsonRpcSigner,
  contractIdentity?: string | DealContractIdentity,
  options?: ResolveLifecycleOptions
): Promise<string> {
  if (chainDealId < 0) throw new Error('Invalid chain deal ID.');
  return executeLifecycleTx(signer, contractIdentity, options, 'raiseDispute', (c) =>
    c.raiseDispute(BigInt(chainDealId))
  );
}

export async function resolveDisputeOnChain(
  chainDealId: number,
  toSeller: boolean,
  signer: JsonRpcSigner,
  contractIdentity?: string | DealContractIdentity,
  options?: ResolveLifecycleOptions
): Promise<string> {
  if (chainDealId < 0) throw new Error('Invalid chain deal ID.');
  return executeLifecycleTx(signer, contractIdentity, options, 'resolveDispute', (c) =>
    c.resolveDispute(BigInt(chainDealId), toSeller)
  );
}
