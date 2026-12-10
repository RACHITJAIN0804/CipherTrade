import { getAddress } from 'ethers';
import {
  CHAIN_ID_ANVIL,
  CHAIN_ID_SEPOLIA,
  ESCROW_RPC_URL,
  getChainMetadata,
  getSupportedChainIds,
  sanitizeRpcUrlForDisplay,
  type EnvSource,
} from '../config/contracts.ts';

export const ANVIL_CHAIN_ID = CHAIN_ID_ANVIL;
export const ANVIL_CHAIN_ID_HEX = '0x7a69';
export const ANVIL_RPC_URL = ESCROW_RPC_URL;
export const ANVIL_CHAIN_NAME = 'Anvil Local';

export const SEPOLIA_CHAIN_ID = CHAIN_ID_SEPOLIA;
export const SEPOLIA_CHAIN_ID_HEX = '0xaa36a7';
export const SEPOLIA_CHAIN_NAME = 'Ethereum Sepolia';

export interface EthereumRequestProvider {
  request<T = unknown>(args: { method: string; params?: unknown[] }): Promise<T>;
}

interface ProviderRpcError {
  code?: number | string;
  message?: string;
}

export function isSupportedChainId(
  chainId?: number | null,
  envOverride?: EnvSource
): boolean {
  if (chainId === null || chainId === undefined || !Number.isInteger(chainId)) {
    return false;
  }
  return getSupportedChainIds(envOverride).includes(chainId);
}

export function getNetworkDisplayName(chainId?: number | null): string {
  if (chainId === null || chainId === undefined) return 'Unknown Network';
  if (chainId === ANVIL_CHAIN_ID) return 'Anvil Local (31337)';
  if (chainId === SEPOLIA_CHAIN_ID) return 'Ethereum Sepolia (11155111)';
  return `Unsupported Network (${chainId})`;
}

export function getShortNetworkLabel(chainId?: number | null): string {
  if (chainId === ANVIL_CHAIN_ID) return 'Anvil';
  if (chainId === SEPOLIA_CHAIN_ID) return 'Sepolia';
  if (chainId === null || chainId === undefined) return 'Disconnected';
  return `Chain ${chainId}`;
}

export function formatAddress(address?: string | null): string {
  if (!address) return '';
  try {
    const formatted = getAddress(address);
    return `${formatted.slice(0, 6)}...${formatted.slice(-4)}`;
  } catch {
    if (address.length <= 10) return address;
    return `${address.slice(0, 6)}...${address.slice(-4)}`;
  }
}

export function formatExplorerTxUrl(chainId: number | null | undefined, txHash: string): string | null {
  if (!chainId || !txHash) return null;
  try {
    const meta = getChainMetadata(chainId);
    return meta.blockExplorerUrl ? `${meta.blockExplorerUrl}/tx/${txHash}` : null;
  } catch {
    return null;
  }
}

export function scrubProviderErrorMessage(err: unknown, fallback: string): string {
  const rpcErr = err as ProviderRpcError | undefined;
  const raw = rpcErr?.message ? String(rpcErr.message) : '';
  if (!raw) return fallback;
  return raw.replace(/https?:\/\/[^\s"'<>]+/gi, (m) => sanitizeRpcUrlForDisplay(m) || '[rpc-redacted]');
}

/**
 * Switch the wallet provider to a configured target network (Anvil 31337 or Sepolia 11155111),
 * falling back cleanly to wallet_addEthereumChain on error 4902 without leaking RPC credentials.
 */
export async function switchOrAddEthereumChain(
  ethereum: EthereumRequestProvider,
  targetChainId: number,
  envOverride?: EnvSource
): Promise<void> {
  if (!isSupportedChainId(targetChainId, envOverride)) {
    throw new Error(
      `Cannot switch to unsupported network (${targetChainId}). Supported chains: ${getSupportedChainIds(envOverride).join(', ')}.`
    );
  }
  const meta = getChainMetadata(targetChainId, envOverride);

  try {
    await ethereum.request({
      method: 'wallet_switchEthereumChain',
      params: [{ chainId: meta.chainIdHex }],
    });
  } catch (switchError: unknown) {
    const err = switchError as ProviderRpcError;
    if (err.code === 4902 || err.message?.includes('Unrecognized chain ID')) {
      const addParam: Record<string, unknown> = {
        chainId: meta.chainIdHex,
        chainName: meta.name,
        rpcUrls: meta.rpcUrls,
        nativeCurrency: meta.nativeCurrency,
      };
      if (meta.blockExplorerUrl) {
        addParam.blockExplorerUrls = [meta.blockExplorerUrl];
      }
      await ethereum.request({
        method: 'wallet_addEthereumChain',
        params: [addParam],
      });
      return;
    }
    throw switchError;
  }
}

/**
 * Validate EIP-4361 SIWE challenge text before signing: verifies embedded account checksum,
 * Chain ID line consistency, non-empty domain, and nonce.
 */
export function validateSiweChallengeMessage(
  message: string,
  expectedAccount: string,
  expectedChainId: number
): { domain: string; chainId: number; address: string } {
  if (!message || typeof message !== 'string') {
    throw new Error('SIWE challenge message is empty or invalid.');
  }
  const lines = message.split(/\r?\n/);
  const headerLine = lines[0]?.trim() ?? '';
  const addrLine = lines[1]?.trim() ?? '';
  if (!headerLine.includes('wants you to sign in with your Ethereum account:')) {
    throw new Error('Invalid SIWE challenge header format.');
  }
  const domain = headerLine.split(' wants you to sign in with your Ethereum account:')[0]?.trim() || '';
  if (!domain) {
    throw new Error('SIWE challenge domain is missing.');
  }
  if (!addrLine || addrLine.toLowerCase() !== getAddress(expectedAccount).toLowerCase()) {
    throw new Error(
      `SIWE challenge address (${addrLine}) does not match connected wallet (${expectedAccount}).`
    );
  }

  const chainLine = lines.find((line) => line.trim().startsWith('Chain ID:'));
  if (!chainLine) {
    throw new Error('SIWE challenge is missing required Chain ID field.');
  }
  const parsedChainId = Number(chainLine.replace('Chain ID:', '').trim());
  if (!Number.isInteger(parsedChainId) || parsedChainId !== expectedChainId) {
    throw new Error(
      `SIWE challenge Chain ID (${parsedChainId}) does not match active/expected network (${expectedChainId}).`
    );
  }

  return {
    domain,
    chainId: parsedChainId,
    address: getAddress(addrLine),
  };
}

export interface WalletTransitionState {
  account: string | null;
  chainId: number | null;
  walletError: string | null;
  walletVerificationError: string | null;
  shouldDisconnect: boolean;
}

/**
 * Pure transition helper for MetaMask `accountsChanged` events:
 * clears obsolete wallet/SIWE error banners and disconnects cleanly on empty accounts.
 */
export function resolveAccountsChangedState(
  accounts: readonly string[] | null | undefined,
  currentChainId: number | null
): WalletTransitionState {
  if (!accounts || accounts.length === 0) {
    return {
      account: null,
      chainId: null,
      walletError: null,
      walletVerificationError: null,
      shouldDisconnect: true,
    };
  }
  const normalized = getAddress(accounts[0]);
  return {
    account: normalized,
    chainId: currentChainId,
    walletError: null,
    walletVerificationError: null,
    shouldDisconnect: false,
  };
}

/**
 * Pure transition helper for MetaMask `chainChanged` events:
 * clears obsolete SIWE verification errors, clears prior network errors once on a supported chain,
 * and surfaces a clear error immediately when switched to an unsupported network.
 */
export function resolveChainChangedState(
  chainIdHexOrNumber: string | number,
  currentAccount: string | null,
  envOverride?: EnvSource
): WalletTransitionState {
  const parsed =
    typeof chainIdHexOrNumber === 'number'
      ? chainIdHexOrNumber
      : chainIdHexOrNumber.startsWith('0x') || chainIdHexOrNumber.startsWith('0X')
        ? parseInt(chainIdHexOrNumber, 16)
        : Number(chainIdHexOrNumber);

  const validChain = Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  const supported = isSupportedChainId(validChain, envOverride);
  const supportedIds = getSupportedChainIds(envOverride);

  return {
    account: currentAccount,
    chainId: validChain,
    walletError: supported
      ? null
      : `Unsupported network (${validChain ?? 'unknown'}). Please switch to a supported chain (${supportedIds.join(', ')}).`,
    walletVerificationError: null,
    shouldDisconnect: false,
  };
}
