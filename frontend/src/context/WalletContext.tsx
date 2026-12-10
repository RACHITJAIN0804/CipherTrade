import React, { createContext, useContext, useState, useEffect, useCallback, useRef } from 'react';
import { BrowserProvider, JsonRpcSigner, getAddress } from 'ethers';
import {
  ANVIL_CHAIN_ID,
  ANVIL_CHAIN_ID_HEX,
  ANVIL_RPC_URL,
  ANVIL_CHAIN_NAME,
  SEPOLIA_CHAIN_ID,
  formatAddress,
  getNetworkDisplayName,
  isSupportedChainId,
  resolveAccountsChangedState,
  resolveChainChangedState,
  scrubProviderErrorMessage,
  switchOrAddEthereumChain,
  validateSiweChallengeMessage,
} from '../utils/wallet';
import { getConfiguredDefaultChainId, getSupportedChainIds } from '../config/contracts';
import { useAuth } from './AuthContext';
import { requestWalletChallenge, verifyWalletSignature } from '../services/walletVerificationService';

export {
  ANVIL_CHAIN_ID,
  ANVIL_CHAIN_ID_HEX,
  ANVIL_RPC_URL,
  ANVIL_CHAIN_NAME,
  SEPOLIA_CHAIN_ID,
  formatAddress,
};

const WALLET_CONNECTED_KEY = 'ciphertrade_wallet_connected';

export interface WalletContextValue {
  account: string | null;
  chainId: number | null;
  defaultChainId: number;
  supportedChainIds: number[];
  networkName: string;
  isConnected: boolean;
  isConnecting: boolean;
  isSupportedNetwork: boolean;
  isCorrectNetwork: boolean;
  walletError: string | null;
  isMetaMaskInstalled: boolean;
  provider: BrowserProvider | null;
  signer: JsonRpcSigner | null;
  connectWallet: () => Promise<void>;
  disconnectWallet: () => void;
  switchToChain: (targetChainId: number) => Promise<boolean>;
  switchToAnvil: () => Promise<void>;
  isChainMatch: (requiredChainId?: number | null) => boolean;
  clearWalletError: () => void;
  formatAddress: (addr?: string | null) => string;

  // Cryptographic Wallet Ownership Verification (SIWE)
  isWalletVerified: boolean;
  isVerifyingWallet: boolean;
  walletVerificationError: string | null;
  verifyWalletOwnership: (expectedChainId?: number) => Promise<boolean>;
  clearWalletVerificationError: () => void;
}

const WalletContext = createContext<WalletContextValue | null>(null);

interface ProviderRpcError extends Error {
  code: number;
  data?: unknown;
}

export function WalletProvider({ children }: { children: React.ReactNode }) {
  const { user, setUser, refreshUser } = useAuth();

  const [account, setAccount] = useState<string | null>(null);
  const [chainId, setChainId] = useState<number | null>(null);
  const [isConnecting, setIsConnecting] = useState(false);
  const [walletError, setWalletError] = useState<string | null>(null);
  const [provider, setProvider] = useState<BrowserProvider | null>(null);
  const [signer, setSigner] = useState<JsonRpcSigner | null>(null);

  const [isVerifyingWallet, setIsVerifyingWallet] = useState(false);
  const [walletVerificationError, setWalletVerificationError] = useState<string | null>(null);
  const connectionSeqRef = useRef(0);
  const accountRef = useRef<string | null>(null);
  const chainIdRef = useRef<number | null>(null);

  useEffect(() => {
    accountRef.current = account;
    chainIdRef.current = chainId;
  }, [account, chainId]);

  const supportedChainIds = getSupportedChainIds();
  let defaultChainId = ANVIL_CHAIN_ID;
  try {
    defaultChainId = getConfiguredDefaultChainId();
  } catch {
    defaultChainId = ANVIL_CHAIN_ID;
  }

  const isMetaMaskInstalled = typeof window !== 'undefined' && !!window.ethereum;
  const isConnected = !!account;
  const isSupportedNetwork = isSupportedChainId(chainId);
  const isCorrectNetwork = isSupportedNetwork;
  const networkName = getNetworkDisplayName(chainId);

  const isWalletVerified = Boolean(
    account &&
      user?.wallet_address &&
      account.toLowerCase() === user.wallet_address.toLowerCase()
  );

  const clearWalletError = useCallback(() => setWalletError(null), []);
  const clearWalletVerificationError = useCallback(() => setWalletVerificationError(null), []);

  const isChainMatch = useCallback(
    (requiredChainId?: number | null) => {
      if (chainId === null) return false;
      if (requiredChainId !== undefined && requiredChainId !== null) {
        return chainId === requiredChainId;
      }
      return isSupportedNetwork;
    },
    [chainId, isSupportedNetwork]
  );

  const disconnectWallet = useCallback(() => {
    setAccount(null);
    setChainId(null);
    setProvider(null);
    setSigner(null);
    setWalletError(null);
    setWalletVerificationError(null);
    setIsVerifyingWallet(false);
    try {
      localStorage.removeItem(WALLET_CONNECTED_KEY);
    } catch {
      // Ignore storage errors
    }
  }, []);

  const initProviderAndSigner = useCallback(
    async (ethereum: NonNullable<typeof window.ethereum>, targetAccount?: string): Promise<number | null> => {
      const seq = ++connectionSeqRef.current;
      try {
        const browserProvider = new BrowserProvider(ethereum);
        const network = await browserProvider.getNetwork();
        if (seq !== connectionSeqRef.current) return null;

        const currentChainId = Number(network.chainId);
        setProvider(browserProvider);
        setChainId(currentChainId);

        let currentSigner: JsonRpcSigner | null = null;
        try {
          currentSigner = await browserProvider.getSigner();
        } catch {
          currentSigner = null;
        }
        if (seq !== connectionSeqRef.current) return null;
        setSigner(currentSigner);

        if (targetAccount) {
          setAccount(getAddress(targetAccount));
        } else if (currentSigner) {
          const addr = await currentSigner.getAddress();
          if (seq !== connectionSeqRef.current) return null;
          setAccount(getAddress(addr));
        }

        if (isSupportedChainId(currentChainId)) {
          setWalletError(null);
        } else {
          setWalletError(
            `Unsupported network (${currentChainId}). Please switch to Anvil Local (${ANVIL_CHAIN_ID}) or Ethereum Sepolia (${SEPOLIA_CHAIN_ID}).`
          );
        }

        return currentChainId;
      } catch (err: unknown) {
        if (seq === connectionSeqRef.current) {
          setWalletError(scrubProviderErrorMessage(err, 'Failed to initialize wallet connection.'));
        }
        return null;
      }
    },
    []
  );

  const switchToChain = useCallback(
    async (targetChainId: number): Promise<boolean> => {
      if (!window.ethereum) {
        setWalletError('MetaMask is not installed. Please install MetaMask to switch networks.');
        return false;
      }
      setWalletError(null);
      try {
        await switchOrAddEthereumChain(window.ethereum, targetChainId);
        // Revalidate live provider chain ID after switch completes
        const activeChainId = await initProviderAndSigner(window.ethereum);
        if (activeChainId !== targetChainId) {
          setWalletError(
            `Wallet remained on chain ${activeChainId ?? 'unknown'} instead of requested ${getNetworkDisplayName(targetChainId)}.`
          );
          return false;
        }
        return true;
      } catch (switchError: unknown) {
        const err = switchError as ProviderRpcError;
        if (err.code === 4001) {
          setWalletError('Network switch request was rejected in MetaMask.');
        } else {
          setWalletError(
            scrubProviderErrorMessage(
              switchError,
              `Failed to switch to ${getNetworkDisplayName(targetChainId)}.`
            )
          );
        }
        return false;
      }
    },
    [initProviderAndSigner]
  );

  const switchToAnvil = useCallback(async () => {
    await switchToChain(ANVIL_CHAIN_ID);
  }, [switchToChain]);

  const connectWallet = useCallback(async () => {
    if (!window.ethereum) {
      setWalletError('MetaMask is not detected. Please install the MetaMask browser extension.');
      return;
    }

    setIsConnecting(true);
    setWalletError(null);

    try {
      const accounts = await window.ethereum.request<string[]>({
        method: 'eth_requestAccounts',
      });

      if (!accounts || accounts.length === 0) {
        throw new Error('No accounts authorized in MetaMask.');
      }

      await initProviderAndSigner(window.ethereum, accounts[0]);

      try {
        localStorage.setItem(WALLET_CONNECTED_KEY, 'true');
      } catch {
        // Ignore storage errors
      }
    } catch (err: unknown) {
      const rpcErr = err as ProviderRpcError;
      if (rpcErr.code === 4001) {
        setWalletError('Wallet connection rejected by user.');
      } else if (rpcErr.code === -32002) {
        setWalletError('MetaMask connection request already pending. Please open MetaMask.');
      } else {
        setWalletError(scrubProviderErrorMessage(err, 'Failed to connect MetaMask wallet.'));
      }
      disconnectWallet();
    } finally {
      setIsConnecting(false);
    }
  }, [disconnectWallet, initProviderAndSigner]);

  useEffect(() => {
    let isMounted = true;

    async function checkExistingConnection() {
      if (!window.ethereum) return;
      const wasConnected = localStorage.getItem(WALLET_CONNECTED_KEY) === 'true';
      if (!wasConnected) return;

      try {
        const accounts = await window.ethereum.request<string[]>({
          method: 'eth_accounts',
        });

        if (isMounted && accounts && accounts.length > 0) {
          await initProviderAndSigner(window.ethereum, accounts[0]);
        } else if (isMounted) {
          disconnectWallet();
        }
      } catch {
        if (isMounted) disconnectWallet();
      }
    }

    checkExistingConnection();
    return () => {
      isMounted = false;
    };
  }, [disconnectWallet, initProviderAndSigner]);

  useEffect(() => {
    const ethereum = window.ethereum;
    if (!ethereum || !ethereum.on || !ethereum.removeListener) return;

    const handleAccountsChanged = (accounts: unknown) => {
      const accs = accounts as string[];
      const transition = resolveAccountsChangedState(accs, chainIdRef.current);
      setWalletError(transition.walletError);
      setWalletVerificationError(transition.walletVerificationError);
      if (transition.shouldDisconnect) {
        connectionSeqRef.current += 1;
        disconnectWallet();
      } else if (transition.account) {
        setAccount(transition.account);
        void initProviderAndSigner(ethereum, transition.account);
      }
    };

    const handleChainChanged = (chainIdHex: unknown) => {
      const transition = resolveChainChangedState(String(chainIdHex), accountRef.current);
      setChainId(transition.chainId);
      setWalletError(transition.walletError);
      setWalletVerificationError(transition.walletVerificationError);
      void initProviderAndSigner(ethereum);
    };

    const handleDisconnect = () => {
      disconnectWallet();
    };

    ethereum.on('accountsChanged', handleAccountsChanged);
    ethereum.on('chainChanged', handleChainChanged);
    ethereum.on('disconnect', handleDisconnect);

    return () => {
      ethereum.removeListener?.('accountsChanged', handleAccountsChanged);
      ethereum.removeListener?.('chainChanged', handleChainChanged);
      ethereum.removeListener?.('disconnect', handleDisconnect);
    };
  }, [disconnectWallet, initProviderAndSigner]);

  const verifyWalletOwnership = useCallback(
    async (expectedChainId?: number): Promise<boolean> => {
      if (!account || !signer) {
        setWalletVerificationError('Please connect your MetaMask wallet first.');
        return false;
      }
      const requiredChain = expectedChainId ?? chainId ?? defaultChainId;
      if (!isSupportedChainId(chainId)) {
        setWalletVerificationError(
          `Unsupported network (${chainId ?? 'unknown'}). Please switch to Anvil Local (${ANVIL_CHAIN_ID}) or Ethereum Sepolia (${SEPOLIA_CHAIN_ID}) before verifying.`
        );
        return false;
      }
      if (chainId !== requiredChain) {
        setWalletVerificationError(
          `Active wallet network (${getNetworkDisplayName(chainId)}) does not match required network (${getNetworkDisplayName(requiredChain)}).`
        );
        return false;
      }

      setIsVerifyingWallet(true);
      setWalletVerificationError(null);

      try {
        const challenge = await requestWalletChallenge(account);

        validateSiweChallengeMessage(challenge.message, account, requiredChain);

        const currentSignerAddress = await signer.getAddress();
        if (currentSignerAddress.toLowerCase() !== account.toLowerCase()) {
          throw new Error('Active MetaMask account changed. Please try again.');
        }

        const signature = await signer.signMessage(challenge.message);

        const postSignerAddress = await signer.getAddress();
        if (postSignerAddress.toLowerCase() !== account.toLowerCase()) {
          throw new Error('Active MetaMask account changed during signing. Please try again.');
        }

        const result = await verifyWalletSignature(challenge.message, signature);
        if (result.user) {
          setUser(result.user);
        } else {
          await refreshUser();
        }
        return true;
      } catch (err: unknown) {
        const rpcErr = err as { code?: number | string; message?: string; response?: { data?: { detail?: string } } };
        let errorMsg = 'Failed to verify wallet ownership.';

        if (rpcErr.code === 4001 || rpcErr.code === 'ACTION_REJECTED') {
          errorMsg = 'Signature request was rejected in MetaMask.';
        } else if (rpcErr.response?.data?.detail) {
          errorMsg = rpcErr.response.data.detail;
        } else if (rpcErr.message) {
          errorMsg = scrubProviderErrorMessage(rpcErr, errorMsg);
        }

        setWalletVerificationError(errorMsg);
        return false;
      } finally {
        setIsVerifyingWallet(false);
      }
    },
    [account, chainId, defaultChainId, signer, setUser, refreshUser]
  );

  return (
    <WalletContext.Provider
      value={{
        account,
        chainId,
        defaultChainId,
        supportedChainIds,
        networkName,
        isConnected,
        isConnecting,
        isSupportedNetwork,
        isCorrectNetwork,
        walletError,
        isMetaMaskInstalled,
        provider,
        signer,
        connectWallet,
        disconnectWallet,
        switchToChain,
        switchToAnvil,
        isChainMatch,
        clearWalletError,
        formatAddress,
        isWalletVerified,
        isVerifyingWallet,
        walletVerificationError,
        verifyWalletOwnership,
        clearWalletVerificationError,
      }}
    >
      {children}
    </WalletContext.Provider>
  );
}

export function useWallet(): WalletContextValue {
  const ctx = useContext(WalletContext);
  if (!ctx) {
    throw new Error('useWallet must be used inside a WalletProvider');
  }
  return ctx;
}
