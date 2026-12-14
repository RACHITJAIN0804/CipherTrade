import { getAddress, isAddress } from 'ethers';
import CipherTradeEscrowABI from '../contracts/CipherTradeEscrowABI.json' with { type: 'json' };
import CipherTradeEscrowV2ABI from '../contracts/CipherTradeEscrowV2ABI.ts';
import CipherTradeEscrowV3ABI from '../contracts/CipherTradeEscrowV3ABI.ts';
import ERC20_ABI from '../contracts/ERC20ABI.ts';

// ─── Supported Chains ────────────────────────────────────────────────────────
export const CHAIN_ID_ANVIL = 31337;
export const CHAIN_ID_SEPOLIA = 11155111;
export const SUPPORTED_CHAIN_IDS = [CHAIN_ID_ANVIL, CHAIN_ID_SEPOLIA] as const;
export type SupportedChainId = (typeof SUPPORTED_CHAIN_IDS)[number];

export const ZERO_ADDRESS = '0x0000000000000000000000000000000000000000' as const;

export type EnvSource = Record<string, string | boolean | undefined>;
export type EscrowContractVersionKey = 'v1' | 'v2' | 'v3';

export interface ChainMetadata {
  chainId: number;
  chainIdHex: string;
  name: string;
  shortName: string;
  rpcUrls: string[];
  blockExplorerUrl: string | null;
  nativeCurrency: {
    name: string;
    symbol: string;
    decimals: number;
  };
  isTestnet: boolean;
}

export interface ResolvedContractConfig {
  version: EscrowContractVersionKey;
  chainId: number;
  address: string;
  abi: typeof CipherTradeEscrowABI | typeof CipherTradeEscrowV2ABI | typeof CipherTradeEscrowV3ABI;
  rpcUrl: string;
  isConfigured: boolean;
}

export function getEnvValue(key: string, envOverride?: EnvSource): string {
  if (envOverride && key in envOverride) {
    const val = envOverride[key];
    return typeof val === 'string' ? val.trim() : '';
  }
  if (typeof import.meta !== 'undefined' && import.meta.env && key in import.meta.env) {
    const val = (import.meta.env as Record<string, unknown>)[key];
    if (typeof val === 'string') return val.trim();
  }
  if (typeof process !== 'undefined' && process.env && key in process.env) {
    const val = process.env[key];
    if (typeof val === 'string') return val.trim();
  }
  return '';
}

export function isProductionEnv(envOverride?: EnvSource): boolean {
  if (envOverride && 'PROD' in envOverride) {
    const val = envOverride.PROD;
    return val === true || val === 'true' || val === '1';
  }
  if (envOverride && 'NODE_ENV' in envOverride) {
    return String(envOverride.NODE_ENV).toLowerCase() === 'production';
  }
  if (typeof import.meta !== 'undefined' && import.meta.env) {
    const metaEnv = import.meta.env as Record<string, unknown>;
    if (typeof metaEnv.PROD === 'boolean') return metaEnv.PROD;
  }
  if (typeof process !== 'undefined' && process.env?.NODE_ENV) {
    return process.env.NODE_ENV.toLowerCase() === 'production';
  }
  return false;
}

export function isValidNonZeroAddress(addr?: string | null): boolean {
  if (!addr || typeof addr !== 'string') return false;
  const trimmed = addr.trim();
  if (!trimmed || !isAddress(trimmed)) return false;
  try {
    return getAddress(trimmed).toLowerCase() !== ZERO_ADDRESS.toLowerCase();
  } catch {
    return false;
  }
}

export function sanitizeRpcUrlForDisplay(url?: string | null): string {
  if (!url || typeof url !== 'string') return '';
  const trimmed = url.trim();
  if (!trimmed) return '';
  try {
    const parsed = new URL(trimmed);
    const portSuffix = parsed.port ? `:${parsed.port}` : '';
    return `${parsed.protocol}//${parsed.hostname}${portSuffix}`;
  } catch {
    return '[configured-rpc]';
  }
}

export function validateAbiArray(abi: unknown, versionLabel: string): void {
  if (!Array.isArray(abi) || abi.length === 0) {
    throw new Error(`Invalid or missing ${versionLabel.toUpperCase()} contract ABI configuration.`);
  }
}

// ─── Legacy V1 / Shared Exports (Preserved for V1/V2 backward compatibility) ─
/** Deployed V1 contract address (DO NOT change — legacy Anvil deals still use this). */
export const ESCROW_CONTRACT_ADDRESS = '0x5FbDB2315678afecb367f032d93F642f64180aa3' as const;
export const ANVIL_DEFAULT_V1_CONTRACT_ADDRESS = ESCROW_CONTRACT_ADDRESS;
export const ANVIL_DEFAULT_V2_CONTRACT_ADDRESS = '0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512' as const;
export const ANVIL_DEFAULT_V3_CONTRACT_ADDRESS = '0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0' as const;
export const ESCROW_ABI = CipherTradeEscrowABI;

export const ESCROW_V2_CONTRACT_ADDRESS = getEnvValue('VITE_ESCROW_V2_CONTRACT_ADDRESS');
export const ESCROW_V2_ABI = CipherTradeEscrowV2ABI;

export const ESCROW_V3_CONTRACT_ADDRESS = (
  getEnvValue('VITE_ESCROW_V3_CONTRACT_ADDRESS') ||
  getEnvValue('VITE_ANVIL_ESCROW_V3_CONTRACT_ADDRESS')
);
export const SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS = getEnvValue('VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS');
export const ESCROW_V3_ABI = CipherTradeEscrowV3ABI;
export { ERC20_ABI };

export const ESCROW_CHAIN_ID = CHAIN_ID_ANVIL;
export const ESCROW_RPC_URL = 'http://127.0.0.1:8545';

export function getConfiguredDefaultChainId(envOverride?: EnvSource): number {
  const raw = getEnvValue('VITE_CHAIN_ID', envOverride);
  if (!raw) {
    if (isProductionEnv(envOverride)) {
      throw new Error(
        'Missing mandatory VITE_CHAIN_ID configuration in production build. ' +
        'Set VITE_CHAIN_ID=11155111 for Sepolia or 31337 for local development.'
      );
    }
    return CHAIN_ID_ANVIL;
  }
  if (!/^\d+$/.test(raw)) {
    throw new Error(`Invalid VITE_CHAIN_ID "${raw}". Expected an EIP-155 integer chain ID.`);
  }
  const parsed = Number(raw);
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(parsed)) {
    throw new Error(
      `Unsupported VITE_CHAIN_ID "${parsed}". Supported chains: ${SUPPORTED_CHAIN_IDS.join(', ')}.`
    );
  }
  return parsed;
}

export function getSupportedChainIds(envOverride?: EnvSource): number[] {
  const rawList = getEnvValue('VITE_SUPPORTED_CHAIN_IDS', envOverride);
  if (!rawList) {
    return [...SUPPORTED_CHAIN_IDS];
  }
  const parsed = rawList
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => {
      if (!/^\d+$/.test(s)) {
        throw new Error(`Invalid chain ID "${s}" in VITE_SUPPORTED_CHAIN_IDS.`);
      }
      return Number(s);
    });
  for (const cid of parsed) {
    if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(cid)) {
      throw new Error(
        `Unsupported chain ID "${cid}" in VITE_SUPPORTED_CHAIN_IDS. Supported: ${SUPPORTED_CHAIN_IDS.join(', ')}.`
      );
    }
  }
  return parsed.length > 0 ? Array.from(new Set(parsed)) : [...SUPPORTED_CHAIN_IDS];
}

export function getChainMetadata(chainId: number, envOverride?: EnvSource): ChainMetadata {
  if (chainId === CHAIN_ID_ANVIL) {
    const customRpc = getEnvValue('VITE_ANVIL_RPC_URL', envOverride);
    return {
      chainId: CHAIN_ID_ANVIL,
      chainIdHex: '0x7a69',
      name: 'Anvil Local',
      shortName: 'Anvil',
      rpcUrls: [customRpc || ESCROW_RPC_URL],
      blockExplorerUrl: null,
      nativeCurrency: { name: 'Ether', symbol: 'ETH', decimals: 18 },
      isTestnet: true,
    };
  }
  if (chainId === CHAIN_ID_SEPOLIA) {
    const sepoliaRpc = getEnvValue('VITE_SEPOLIA_RPC_URL', envOverride);
    const explorer = getEnvValue('VITE_SEPOLIA_EXPLORER_URL', envOverride) || 'https://sepolia.etherscan.io';
    return {
      chainId: CHAIN_ID_SEPOLIA,
      chainIdHex: '0xaa36a7',
      name: 'Ethereum Sepolia',
      shortName: 'Sepolia',
      rpcUrls: sepoliaRpc ? [sepoliaRpc] : ['https://rpc.sepolia.org'],
      blockExplorerUrl: explorer.replace(/\/+$/, ''),
      nativeCurrency: { name: 'Sepolia Ether', symbol: 'ETH', decimals: 18 },
      isTestnet: true,
    };
  }
  throw new Error(
    `Unsupported chain ID "${chainId}". Configured networks: Anvil (${CHAIN_ID_ANVIL}), Sepolia (${CHAIN_ID_SEPOLIA}).`
  );
}

/**
 * Collect lowercase normalized Anvil default and explicitly configured Anvil contract
 * addresses so Sepolia (11155111) never reuses or collides with local Anvil deployments.
 */
function getForbiddenAnvilAddressesForSepolia(
  defaultChainId: number,
  envOverride?: EnvSource
): Set<string> {
  const forbidden = new Set<string>([
    ANVIL_DEFAULT_V1_CONTRACT_ADDRESS.toLowerCase(),
    ANVIL_DEFAULT_V2_CONTRACT_ADDRESS.toLowerCase(),
    ANVIL_DEFAULT_V3_CONTRACT_ADDRESS.toLowerCase(),
  ]);

  const anvilCandidates = [
    getEnvValue('VITE_ESCROW_CONTRACT_ADDRESS', envOverride),
    getEnvValue('VITE_ANVIL_ESCROW_V2_CONTRACT_ADDRESS', envOverride),
    getEnvValue('VITE_ANVIL_ESCROW_V3_CONTRACT_ADDRESS', envOverride),
  ];
  if (defaultChainId === CHAIN_ID_ANVIL) {
    anvilCandidates.push(
      getEnvValue('VITE_ESCROW_V2_CONTRACT_ADDRESS', envOverride),
      getEnvValue('VITE_ESCROW_V3_CONTRACT_ADDRESS', envOverride)
    );
  }

  for (const candidate of anvilCandidates) {
    if (isValidNonZeroAddress(candidate)) {
      forbidden.add(getAddress(candidate).toLowerCase());
    }
  }
  return forbidden;
}

/**
 * Validate a non-empty Sepolia contract address with case-insensitive checksum
 * normalization and strict rejection of zero, malformed, and local Anvil addresses.
 */
function validateSepoliaContractAddress(
  rawAddress: string,
  version: EscrowContractVersionKey,
  defaultChainId: number,
  envOverride?: EnvSource
): string {
  const trimmed = rawAddress.trim();
  if (!isAddress(trimmed.toLowerCase())) {
    throw new Error(
      `Invalid Sepolia CipherTradeEscrow${version.toUpperCase()} contract address "${trimmed}".`
    );
  }
  const checksummed = getAddress(trimmed.toLowerCase());
  if (checksummed.toLowerCase() === ZERO_ADDRESS.toLowerCase()) {
    throw new Error(
      `Sepolia CipherTradeEscrow${version.toUpperCase()} contract address cannot be the zero address.`
    );
  }
  const forbiddenAnvil = getForbiddenAnvilAddressesForSepolia(defaultChainId, envOverride);
  if (forbiddenAnvil.has(checksummed.toLowerCase())) {
    throw new Error(
      `Sepolia CipherTradeEscrow${version.toUpperCase()} address cannot reference a known or configured local Anvil deployment address (${checksummed}).`
    );
  }
  return checksummed;
}

/**
 * Resolve configured contract address for a given version and EIP-155 chain ID.
 * Never falls back from V3 -> V2 -> V1 and never leaks Anvil addresses onto Sepolia.
 */
export function resolveConfiguredContractAddress(
  version: EscrowContractVersionKey,
  chainId: number,
  envOverride?: EnvSource
): string {
  const defaultChainId = (() => {
    try {
      return getConfiguredDefaultChainId(envOverride);
    } catch {
      return CHAIN_ID_ANVIL;
    }
  })();
  const prod = isProductionEnv(envOverride);

  if (chainId === CHAIN_ID_ANVIL) {
    if (version === 'v1') {
      const explicitV1 = getEnvValue('VITE_ESCROW_CONTRACT_ADDRESS', envOverride);
      if (isValidNonZeroAddress(explicitV1)) {
        return getAddress(explicitV1);
      }
      if (prod) {
        return '';
      }
      return ESCROW_CONTRACT_ADDRESS;
    }
    if (version === 'v2') {
      const explicitV2 =
        getEnvValue('VITE_ANVIL_ESCROW_V2_CONTRACT_ADDRESS', envOverride) ||
        (defaultChainId === CHAIN_ID_ANVIL ? getEnvValue('VITE_ESCROW_V2_CONTRACT_ADDRESS', envOverride) : '');
      return isValidNonZeroAddress(explicitV2) ? getAddress(explicitV2) : '';
    }
    if (version === 'v3') {
      const explicitV3 =
        getEnvValue('VITE_ANVIL_ESCROW_V3_CONTRACT_ADDRESS', envOverride) ||
        (defaultChainId === CHAIN_ID_ANVIL ? getEnvValue('VITE_ESCROW_V3_CONTRACT_ADDRESS', envOverride) : '');
      return isValidNonZeroAddress(explicitV3) ? getAddress(explicitV3) : '';
    }
  }

  if (chainId === CHAIN_ID_SEPOLIA) {
    if (version === 'v1') {
      const sepV1 = getEnvValue('VITE_SEPOLIA_ESCROW_CONTRACT_ADDRESS', envOverride);
      return sepV1 ? validateSepoliaContractAddress(sepV1, 'v1', defaultChainId, envOverride) : '';
    }
    if (version === 'v2') {
      const sepV2 =
        getEnvValue('VITE_SEPOLIA_ESCROW_V2_CONTRACT_ADDRESS', envOverride) ||
        (defaultChainId === CHAIN_ID_SEPOLIA ? getEnvValue('VITE_ESCROW_V2_CONTRACT_ADDRESS', envOverride) : '');
      return sepV2 ? validateSepoliaContractAddress(sepV2, 'v2', defaultChainId, envOverride) : '';
    }
    if (version === 'v3') {
      const sepV3 =
        getEnvValue('VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS', envOverride) ||
        (defaultChainId === CHAIN_ID_SEPOLIA ? getEnvValue('VITE_ESCROW_V3_CONTRACT_ADDRESS', envOverride) : '');
      return sepV3 ? validateSepoliaContractAddress(sepV3, 'v3', defaultChainId, envOverride) : '';
    }
  }

  return '';
}

export function getContractAbiForVersion(version: EscrowContractVersionKey) {
  if (version === 'v1') {
    validateAbiArray(ESCROW_ABI, 'v1');
    return ESCROW_ABI;
  }
  if (version === 'v2') {
    validateAbiArray(ESCROW_V2_ABI, 'v2');
    return ESCROW_V2_ABI;
  }
  if (version === 'v3') {
    validateAbiArray(ESCROW_V3_ABI, 'v3');
    return ESCROW_V3_ABI;
  }
  throw new Error(`Unsupported contract version: "${String(version)}".`);
}

export function resolveEscrowContractConfig(
  version: EscrowContractVersionKey,
  chainId: number = CHAIN_ID_ANVIL,
  envOverride?: EnvSource
): ResolvedContractConfig {
  const meta = getChainMetadata(chainId, envOverride);
  const address = resolveConfiguredContractAddress(version, chainId, envOverride);
  const abi = getContractAbiForVersion(version);

  if (!address) {
    const varHint =
      version === 'v3'
        ? chainId === CHAIN_ID_SEPOLIA
          ? 'VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS'
          : 'VITE_ESCROW_V3_CONTRACT_ADDRESS'
        : version === 'v2'
          ? chainId === CHAIN_ID_SEPOLIA
            ? 'VITE_SEPOLIA_ESCROW_V2_CONTRACT_ADDRESS'
            : 'VITE_ESCROW_V2_CONTRACT_ADDRESS'
          : chainId === CHAIN_ID_SEPOLIA
            ? 'VITE_SEPOLIA_ESCROW_CONTRACT_ADDRESS'
            : 'VITE_ESCROW_CONTRACT_ADDRESS';
    throw new Error(
      `CipherTradeEscrow${version.toUpperCase()} contract address is not configured for ${meta.name} (chainId ${chainId}). ` +
      `Set ${varHint} in your environment configuration.`
    );
  }

  // Enforce separation: V2 and V3 must never point to V1 legacy address or to each other on the same chain.
  const v1Addr = resolveConfiguredContractAddress('v1', chainId, envOverride);
  const v2Addr = resolveConfiguredContractAddress('v2', chainId, envOverride);
  const v3Addr = resolveConfiguredContractAddress('v3', chainId, envOverride);

  if (version === 'v2') {
    if (v1Addr && address.toLowerCase() === v1Addr.toLowerCase()) {
      throw new Error(`Contract configuration error: V2 address cannot equal V1 address (${v1Addr}).`);
    }
    if (v3Addr && address.toLowerCase() === v3Addr.toLowerCase()) {
      throw new Error(`Contract configuration error: V2 address cannot equal V3 address (${v3Addr}).`);
    }
  }
  if (version === 'v3') {
    if (v1Addr && address.toLowerCase() === v1Addr.toLowerCase()) {
      throw new Error(`Contract configuration error: V3 address cannot equal V1 address (${v1Addr}).`);
    }
    if (v2Addr && address.toLowerCase() === v2Addr.toLowerCase()) {
      throw new Error(`Contract configuration error: V3 address cannot equal V2 address (${v2Addr}).`);
    }
  }

  return {
    version,
    chainId,
    address,
    abi,
    rpcUrl: meta.rpcUrls[0] || '',
    isConfigured: true,
  };
}

export interface AuthoritativeVersionInput {
  currency?: string | null;
  tokenAddress?: string | null;
  dealContractVersion?: EscrowContractVersionKey | string | null;
  explicitVersion?: EscrowContractVersionKey | string | null;
  chainId?: number | null;
  tokenRegistryV3Address?: string | null;
  hasTokenRegistryResponse?: boolean;
  envOverride?: EnvSource;
}

function normalizeContractVersionStrict(
  raw: string,
  sourceLabel: string
): EscrowContractVersionKey {
  const lower = raw.trim().toLowerCase();
  if (lower === 'v1' || lower === 'v2' || lower === 'v3') {
    return lower;
  }
  throw new Error(
    `Unsupported ${sourceLabel} contract version: "${raw}". Only "v1", "v2", and "v3" are supported.`
  );
}

/**
 * Deterministically resolve the authoritative escrow contract version ('v1' | 'v2' | 'v3')
 * from persisted deal metadata, asset currency/address, token-registry V3 state, and
 * chain-scoped contract configuration — never from untrusted EIP-712 challenge domains or
 * naive presence of a token object in /escrow/tokens.
 */
export function resolveAuthoritativeContractVersion(
  input: AuthoritativeVersionInput
): EscrowContractVersionKey {
  const effectiveChainId = input.chainId ?? getConfiguredDefaultChainId(input.envOverride);
  if (!(SUPPORTED_CHAIN_IDS as readonly number[]).includes(effectiveChainId)) {
    throw new Error(
      `Unsupported chain ID "${effectiveChainId}". Supported networks: ${SUPPORTED_CHAIN_IDS.join(', ')}.`
    );
  }

  const curr = (input.currency || 'ETH').trim().toUpperCase();
  const tokenAddr = input.tokenAddress ? input.tokenAddress.trim() : '';
  const isNativeEth =
    curr === 'ETH' && (!tokenAddr || tokenAddr.toLowerCase() === ZERO_ADDRESS.toLowerCase());

  if (input.dealContractVersion !== undefined && input.dealContractVersion !== null && String(input.dealContractVersion).trim() !== '') {
    const persisted = normalizeContractVersionStrict(
      String(input.dealContractVersion),
      'persisted deal'
    );
    if (!isNativeEth && persisted !== 'v3') {
      throw new Error(
        `Asset "${curr}" (${tokenAddr || 'ERC-20'}) requires V3 escrow and cannot use ${persisted.toUpperCase()}.`
      );
    }
    return persisted;
  }

  if (input.explicitVersion !== undefined && input.explicitVersion !== null && String(input.explicitVersion).trim() !== '') {
    const explicit = normalizeContractVersionStrict(
      String(input.explicitVersion),
      'explicit'
    );
    if (!isNativeEth && explicit !== 'v3') {
      throw new Error(
        `Asset "${curr}" (${tokenAddr || 'ERC-20'}) requires V3 escrow and cannot use ${explicit.toUpperCase()}.`
      );
    }
    return explicit;
  }

  const v3Addr = resolveConfiguredContractAddress('v3', effectiveChainId, input.envOverride);
  const v2Addr = resolveConfiguredContractAddress('v2', effectiveChainId, input.envOverride);
  const v1Addr = resolveConfiguredContractAddress('v1', effectiveChainId, input.envOverride);

  if (!isNativeEth) {
    if (!v3Addr) {
      throw new Error(
        `Asset "${curr}" requires CipherTradeEscrowV3, which is not configured for chain ${effectiveChainId}.`
      );
    }
    if (input.hasTokenRegistryResponse) {
      if (!input.tokenRegistryV3Address) {
        throw new Error(
          `Asset "${curr}" requires V3 escrow on chain ${effectiveChainId}, but backend token registry reports no V3 deployment.`
        );
      }
      if (getAddress(input.tokenRegistryV3Address).toLowerCase() !== v3Addr.toLowerCase()) {
        throw new Error(
          `V3 contract address mismatch between backend registry (${input.tokenRegistryV3Address}) and frontend config (${v3Addr}) for chain ${effectiveChainId}.`
        );
      }
    }
    return 'v3';
  }

  if (input.hasTokenRegistryResponse) {
    if (input.tokenRegistryV3Address) {
      if (!v3Addr) {
        throw new Error(
          `Backend expects CipherTradeEscrowV3 (${input.tokenRegistryV3Address}) on chain ${effectiveChainId}, but frontend V3 configuration is missing.`
        );
      }
      if (
        !isAddress(input.tokenRegistryV3Address) ||
        getAddress(input.tokenRegistryV3Address).toLowerCase() !== v3Addr.toLowerCase()
      ) {
        throw new Error(
          `Backend V3 address (${input.tokenRegistryV3Address}) does not match configured frontend V3 address (${v3Addr}) on chain ${effectiveChainId}.`
        );
      }
      return 'v3';
    }
    // Backend /escrow/tokens returned v3_contract_address: null (e.g. V2-only Anvil):
    if (v3Addr) {
      throw new Error(
        `Configuration mismatch on chain ${effectiveChainId}: frontend configures V3 (${v3Addr}), but backend reports V3 is unavailable.`
      );
    }
    if (v2Addr) return 'v2';
    if (v1Addr) return 'v1';
    throw new Error(`No escrow contract is configured for chain ${effectiveChainId}.`);
  }

  if (v3Addr) return 'v3';
  if (v2Addr) return 'v2';
  if (v1Addr) return 'v1';
  throw new Error(`No escrow contract is configured for chain ${effectiveChainId}.`);
}

/**
 * Validate production or strict V3 runtime environment readiness without leaking secrets.
 */
export function validateEscrowEnvironment(
  envOverride?: EnvSource,
  options: { requireV3?: boolean } = {}
): { defaultChainId: number; isProduction: boolean; configuredV3Chains: number[] } {
  const isProduction = isProductionEnv(envOverride);
  const defaultChainId = getConfiguredDefaultChainId(envOverride);
  getSupportedChainIds(envOverride);

  // Always validate any configured Sepolia addresses (even when Anvil is active) against Anvil collisions
  for (const sepVer of ['v1', 'v2', 'v3'] as const) {
    resolveConfiguredContractAddress(sepVer, CHAIN_ID_SEPOLIA, envOverride);
  }

  const configuredV3Chains: number[] = [];
  for (const cid of SUPPORTED_CHAIN_IDS) {
    const addr = resolveConfiguredContractAddress('v3', cid, envOverride);
    if (addr) {
      // Trigger cross-version collision checks
      resolveEscrowContractConfig('v3', cid, envOverride);
      configuredV3Chains.push(cid);
    }
  }

  if ((isProduction || options.requireV3) && !configuredV3Chains.includes(defaultChainId)) {
    const varName =
      defaultChainId === CHAIN_ID_SEPOLIA
        ? 'VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS (or VITE_ESCROW_V3_CONTRACT_ADDRESS)'
        : 'VITE_ESCROW_V3_CONTRACT_ADDRESS (or VITE_ANVIL_ESCROW_V3_CONTRACT_ADDRESS)';
    throw new Error(
      `Missing mandatory V3 escrow configuration for primary chain ${defaultChainId}: set ${varName}.`
    );
  }

  return { defaultChainId, isProduction, configuredV3Chains };
}

// ─── Config Interfaces ───────────────────────────────────────────────────────
export interface EscrowContractConfig {
  address: string;
  chainId: number;
  rpcUrl: string;
  abi: typeof CipherTradeEscrowABI;
}

export interface EscrowV2ContractConfig {
  address: string;
  chainId: number;
  rpcUrl: string;
  abi: typeof CipherTradeEscrowV2ABI;
  isConfigured: boolean;
}

export interface EscrowV3ContractConfig {
  address: string;
  chainId: number;
  rpcUrl: string;
  abi: typeof CipherTradeEscrowV3ABI;
  isConfigured: boolean;
}

/** Legacy V1 config — for existing funded Anvil deals only. */
export const escrowConfig: EscrowContractConfig = {
  address: ESCROW_CONTRACT_ADDRESS,
  chainId: ESCROW_CHAIN_ID,
  rpcUrl: ESCROW_RPC_URL,
  abi: ESCROW_ABI,
};

/** V2 dual-consent config (Anvil). */
export const escrowV2Config: EscrowV2ContractConfig = {
  address: ESCROW_V2_CONTRACT_ADDRESS,
  chainId: ESCROW_CHAIN_ID,
  rpcUrl: ESCROW_RPC_URL,
  abi: ESCROW_V2_ABI,
  isConfigured: Boolean(
    isValidNonZeroAddress(ESCROW_V2_CONTRACT_ADDRESS) &&
    ESCROW_V2_CONTRACT_ADDRESS.toLowerCase() !== ESCROW_CONTRACT_ADDRESS.toLowerCase()
  ),
};

/** V3 multi-token config (primary configured chain or Anvil fallback in dev). */
export const escrowV3Config: EscrowV3ContractConfig = {
  address: ESCROW_V3_CONTRACT_ADDRESS,
  chainId: CHAIN_ID_ANVIL,
  rpcUrl: ESCROW_RPC_URL,
  abi: ESCROW_V3_ABI,
  isConfigured: Boolean(
    isValidNonZeroAddress(ESCROW_V3_CONTRACT_ADDRESS) &&
    ESCROW_V3_CONTRACT_ADDRESS.toLowerCase() !== ESCROW_CONTRACT_ADDRESS.toLowerCase() &&
    (!ESCROW_V2_CONTRACT_ADDRESS ||
      ESCROW_V3_CONTRACT_ADDRESS.toLowerCase() !== ESCROW_V2_CONTRACT_ADDRESS.toLowerCase())
  ),
};
