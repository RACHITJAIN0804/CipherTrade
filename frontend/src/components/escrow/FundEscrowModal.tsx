import { useState, useEffect, useRef } from 'react';
import {
  Coins,
  ShieldCheck,
  ShieldAlert,
  Shield,
  AlertTriangle,
  CheckCircle2,
  Copy,
  Check,
  Clock,
  ArrowRight,
  RefreshCw,
  Wallet,
  AlertCircle,
  Database,
} from 'lucide-react';
import { isAddress, getAddress } from 'ethers';
import { useWallet } from '../../context/WalletContext';
import {
  assertTrustedV3ContractAddress,
  ensureErc20AllowanceWithUsdtReset,
  fundEscrowDealWithConsent,
  fundRegisteredDealV3,
  formatContractError,
  inspectErc20FundingReadiness,
  type Erc20FundingReadiness,
  type FundDealResult,
  type FundDealWithConsentResult,
} from '../../services/contractService';
import {
  createEscrowDeal,
  verifyFunding,
  getCanonicalAgreement,
  getCanonicalAgreementByOffer,
  getConsentStatus,
  getEscrowDeal,
  getEscrowDealByOffer,
  listEscrowTokens,
  requestConsentChallenge,
  resolveTrustedConsentDomain,
  verifyConsentSignature,
  validateAndPrepareConsentChallenge,
  getContractFundingPayload,
  type ConsentStatusResponse,
} from '../../services/escrowService';
import { getUser } from '../../services/userService';
import {
  CHAIN_ID_ANVIL,
  resolveAuthoritativeContractVersion,
  resolveConfiguredContractAddress,
} from '../../config/contracts';
import {
  ETH_SENTINEL_ADDRESS,
  computeV3FeeBreakdown,
  formatTokenUnitsExact,
  formatUnixSecondsToDatetimeLocal,
  parseDatetimeLocalToUnixSeconds,
  parseTokenAmountToBaseUnits,
} from '../../utils/numeric';
import { getNetworkDisplayName } from '../../utils/wallet';
import { Modal } from '../ui/Modal';
import { Button } from '../ui/Button';
import { Input } from '../ui/Input';
import { Spinner } from '../ui/Spinner';
import type {
  EscrowContractVersion,
  EscrowDeal,
  EscrowToken,
  EscrowTokenListResponse,
} from '../../types';

export interface FundEscrowModalProps {
  open: boolean;
  onClose: () => void;
  dealId?: string;
  offerId?: string;
  sellerId?: string;
  sellerAddress?: string;
  amountEth?: number | string;
  tokenSymbol?: string;
  tokenDecimals?: number;
  tokenAddress?: string;
  amountBaseUnits?: string;
  dealChainId?: number;
  deliveryDeadline?: number;
  terms?: string;
  agreementHash?: string;
  onSuccess?: (result: { onChain: FundDealResult | FundDealWithConsentResult; deal: EscrowDeal }) => void;
}

type Step =
  | 'form'
  | 'approving_erc20'
  | 'awaiting_signature'
  | 'pending_tx'
  | 'verifying_backend'
  | 'verified'
  | 'verification_failed'
  | 'blockchain_error';

export function FundEscrowModal({
  open,
  onClose,
  dealId: initialDealId = '',
  offerId = '',
  sellerId = '',
  sellerAddress: initialSellerAddress = '',
  amountEth: initialAmountEth = '',
  tokenSymbol: initialTokenSymbol = 'ETH',
  tokenDecimals: initialTokenDecimals = 18,
  tokenAddress: initialTokenAddress = '',
  amountBaseUnits: initialAmountBaseUnits = '',
  dealChainId: initialDealChainId,
  deliveryDeadline: initialDeadline = 0,
  terms: _terms = '',
  agreementHash: initialAgreementHash = '',
  onSuccess,
}: FundEscrowModalProps) {
  const {
    account,
    chainId,
    defaultChainId,
    isConnected,
    signer,
    provider,
    connectWallet,
    switchToChain,
    formatAddress,
    isWalletVerified,
    verifyWalletOwnership,
  } = useWallet();

  // Form & Deal Metadata state
  const [sellerAddr, setSellerAddr] = useState('');
  const [registeredSellerWallet, setRegisteredSellerWallet] = useState<string | null>(null);
  const [checkingSellerWallet, setCheckingSellerWallet] = useState(false);
  const [amount, setAmount] = useState('');
  const [deadlineDate, setDeadlineDate] = useState('');
  const [authoritativeHash, setAuthoritativeHash] = useState<string>(initialAgreementHash || '');
  const [isLoadingAgreement, setIsLoadingAgreement] = useState(false);
  const [agreementError, setAgreementError] = useState<string | null>(null);
  const [activeDealId, setActiveDealId] = useState<string>(initialDealId);
  const [dealRecord, setDealRecord] = useState<EscrowDeal | null>(null);
  const [tokenInfo, setTokenInfo] = useState<EscrowToken | null>(null);
  const [tokenRegistryRes, setTokenRegistryRes] = useState<EscrowTokenListResponse | null>(null);

  // Flow & transaction state
  const [step, setStep] = useState<Step>('form');
  const [approvalStage, setApprovalStage] = useState<string | null>(null);
  const [erc20Readiness, setErc20Readiness] = useState<Erc20FundingReadiness | null>(null);
  const [pendingTxHash, setPendingTxHash] = useState<string | null>(null);
  const [confirmedResult, setConfirmedResult] = useState<FundDealResult | FundDealWithConsentResult | null>(null);
  const [isLoadingPayload, setIsLoadingPayload] = useState(false);
  const [verifiedDeal, setVerifiedDeal] = useState<EscrowDeal | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [verificationError, setVerificationError] = useState<string | null>(null);
  const [copiedHash, setCopiedHash] = useState(false);
  const [copiedTx, setCopiedTx] = useState(false);
  const [copiedDealId, setCopiedDealId] = useState(false);

  // Cryptographic Consent state
  const [consentStatus, setConsentStatus] = useState<ConsentStatusResponse | null>(null);
  const [isLoadingConsent, setIsLoadingConsent] = useState(false);
  const [isSigningConsent, setIsSigningConsent] = useState(false);
  const [consentError, setConsentError] = useState<string | null>(null);
  const [consentSuccess, setConsentSuccess] = useState<string | null>(null);

  // Single-flight duplicate submission guard
  const inFlightSubmitRef = useRef(false);

  useEffect(() => {
    if (!open) return;
    let active = true;

    setStep('form');
    setApprovalStage(null);
    setErc20Readiness(null);
    setPendingTxHash(null);
    setConfirmedResult(null);
    setVerifiedDeal(null);
    setErrorMessage(null);
    setVerificationError(null);
    setActiveDealId(initialDealId);
    setDealRecord(null);
    setTokenInfo(null);
    setTokenRegistryRes(null);
    setSellerAddr(initialSellerAddress);

    if (initialAmountBaseUnits) {
      try {
        setAmount(formatTokenUnitsExact(initialAmountBaseUnits, initialTokenDecimals));
      } catch {
        setAmount(initialAmountEth ? String(initialAmountEth) : '');
      }
    } else {
      setAmount(initialAmountEth ? String(initialAmountEth) : '');
    }

    if (initialDeadline && initialDeadline > 0) {
      try {
        setDeadlineDate(formatUnixSecondsToDatetimeLocal(initialDeadline, 'delivery_deadline'));
      } catch {
        setDeadlineDate('');
      }
    } else {
      setDeadlineDate(
        formatUnixSecondsToDatetimeLocal(Math.floor(Date.now() / 1000) + 24 * 60 * 60, 'delivery_deadline')
      );
    }

    async function hydrateDealAndTokens() {
      let resolvedDeal: EscrowDeal | null = null;
      if (initialDealId) {
        try {
          resolvedDeal = await getEscrowDeal(initialDealId);
        } catch {
          // Ignore if draft doesn't exist yet
        }
      } else if (offerId) {
        try {
          resolvedDeal = await getEscrowDealByOffer(offerId);
        } catch {
          // Draft deal created on consent/fund
        }
      }

      if (!active) return;
      if (resolvedDeal) {
        setDealRecord(resolvedDeal);
        setActiveDealId(resolvedDeal.id);
        if (resolvedDeal.amount_base_units && resolvedDeal.token_decimals != null) {
          setAmount(formatTokenUnitsExact(resolvedDeal.amount_base_units, resolvedDeal.token_decimals));
        }
      }

      const targetChain = resolvedDeal?.chain_id ?? initialDealChainId ?? defaultChainId;
      const targetSym = (resolvedDeal?.token_symbol || initialTokenSymbol || 'ETH').toUpperCase();

      try {
        const tokenList = await listEscrowTokens(targetChain);
        if (!active) return;
        setTokenRegistryRes(tokenList);
        const matched = tokenList.tokens.find((t) => t.symbol.toUpperCase() === targetSym) || null;
        setTokenInfo(matched);
      } catch {
        // Registry fetch error will show gracefully on token panel if needed
      }
    }

    hydrateDealAndTokens();

    if (initialAgreementHash) {
      setAuthoritativeHash(initialAgreementHash);
    } else if (initialDealId) {
      setIsLoadingAgreement(true);
      setAgreementError(null);
      getCanonicalAgreement(initialDealId)
        .then((res) => active && setAuthoritativeHash(res.agreement_hash))
        .catch((err) => active && setAgreementError((err as Error).message || 'Failed to fetch agreement hash.'))
        .finally(() => active && setIsLoadingAgreement(false));
    } else if (offerId) {
      setIsLoadingAgreement(true);
      setAgreementError(null);
      getCanonicalAgreementByOffer(offerId)
        .then((res) => {
          if (!active) return;
          setAuthoritativeHash(res.agreement_hash);
          if (res.deal_id) setActiveDealId(res.deal_id);
        })
        .catch((err) => active && setAgreementError((err as Error).message || 'Failed to fetch agreement hash.'))
        .finally(() => active && setIsLoadingAgreement(false));
    } else {
      setAuthoritativeHash('');
    }

    if (sellerId) {
      setCheckingSellerWallet(true);
      getUser(sellerId)
        .then((sellerInfo) => {
          if (!active) return;
          if (sellerInfo.wallet_address) {
            setRegisteredSellerWallet(sellerInfo.wallet_address);
            setSellerAddr(sellerInfo.wallet_address);
          } else {
            setRegisteredSellerWallet(null);
          }
        })
        .catch(() => active && setRegisteredSellerWallet(null))
        .finally(() => active && setCheckingSellerWallet(false));
    }

    setConsentStatus(null);
    setConsentError(null);
    setConsentSuccess(null);
    const targetConsentId = initialDealId || offerId;
    if (targetConsentId) {
      setIsLoadingConsent(true);
      getConsentStatus(targetConsentId, !initialDealId && Boolean(offerId))
        .then((res) => active && setConsentStatus(res))
        .catch(() => active && setConsentStatus(null))
        .finally(() => active && setIsLoadingConsent(false));
    }

    return () => {
      active = false;
    };
  }, [
    open,
    initialDealId,
    offerId,
    sellerId,
    initialSellerAddress,
    initialAmountEth,
    initialAmountBaseUnits,
    initialTokenDecimals,
    initialTokenSymbol,
    initialDealChainId,
    defaultChainId,
    initialDeadline,
    initialAgreementHash,
  ]);

  const effectiveSymbol = (dealRecord?.token_symbol || initialTokenSymbol || 'ETH').toUpperCase();
  const effectiveDecimals = dealRecord?.token_decimals ?? tokenInfo?.decimals ?? initialTokenDecimals;
  const effectiveTokenAddress =
    dealRecord?.token_address ||
    tokenInfo?.token_address ||
    initialTokenAddress ||
    (effectiveSymbol === 'ETH' ? ETH_SENTINEL_ADDRESS : '');
  const isNativeEth =
    effectiveSymbol === 'ETH' ||
    effectiveTokenAddress.toLowerCase() === ETH_SENTINEL_ADDRESS.toLowerCase();

  const targetChainId = dealRecord?.chain_id ?? initialDealChainId ?? tokenInfo?.chain_id ?? defaultChainId ?? CHAIN_ID_ANVIL;
  let targetVersion: EscrowContractVersion = 'v3';
  let resolvedContractAddr = '';
  let versionResolutionError: string | null = null;
  try {
    targetVersion = resolveAuthoritativeContractVersion({
      currency: effectiveSymbol,
      tokenAddress: effectiveTokenAddress,
      dealContractVersion: dealRecord?.contract_version,
      chainId: targetChainId,
      tokenRegistryV3Address: tokenRegistryRes?.v3_contract_address ?? null,
      hasTokenRegistryResponse: Boolean(tokenRegistryRes),
    });
    const configuredAddr = resolveConfiguredContractAddress(targetVersion, targetChainId);
    if (dealRecord?.contract_address) {
      if (
        configuredAddr &&
        getAddress(dealRecord.contract_address).toLowerCase() !== getAddress(configuredAddr).toLowerCase()
      ) {
        throw new Error(
          `Persisted deal contract (${dealRecord.contract_address}) does not match configured ${targetVersion.toUpperCase()} contract (${configuredAddr}) on chain ${targetChainId}.`
        );
      }
      resolvedContractAddr = getAddress(dealRecord.contract_address);
    } else {
      resolvedContractAddr = configuredAddr;
    }
  } catch (verErr: unknown) {
    versionResolutionError = (verErr as Error)?.message ?? 'Unable to resolve valid escrow contract version.';
  }
  const hasFundingTarget = Boolean(activeDealId || offerId || initialDealId);
  const isContractConfigured = Boolean(
    !versionResolutionError && resolvedContractAddr && isAddress(resolvedContractAddr)
  );
  const isRightNetwork = chainId === targetChainId;

  // Check ERC-20 balance & allowance whenever connected on target chain
  useEffect(() => {
    if (!open || isNativeEth || !provider || !account || !isRightNetwork || !resolvedContractAddr || !effectiveTokenAddress) {
      setErc20Readiness(null);
      return;
    }
    let active = true;
    try {
      const reqUnits =
        dealRecord?.amount_base_units ||
        initialAmountBaseUnits ||
        parseTokenAmountToBaseUnits(amount, effectiveDecimals).baseUnitsStr;
      inspectErc20FundingReadiness(effectiveTokenAddress, account, resolvedContractAddr, reqUnits, provider)
        .then((res) => {
          if (active) setErc20Readiness(res);
        })
        .catch(() => {
          if (active) setErc20Readiness(null);
        });
    } catch {
      setErc20Readiness(null);
    }
    return () => {
      active = false;
    };
  }, [
    open,
    isNativeEth,
    provider,
    account,
    isRightNetwork,
    resolvedContractAddr,
    effectiveTokenAddress,
    dealRecord?.amount_base_units,
    initialAmountBaseUnits,
    amount,
    effectiveDecimals,
    step,
  ]);

  const refreshConsentStatus = async (targetIdOverride?: string, isOfferOverride?: boolean) => {
    const targetId = targetIdOverride || activeDealId || offerId;
    if (!targetId) return;
    setIsLoadingConsent(true);
    try {
      const isOffer = isOfferOverride !== undefined ? isOfferOverride : !activeDealId && Boolean(offerId);
      const res = await getConsentStatus(targetId, isOffer);
      setConsentStatus(res);
      if (res.deal_id && !activeDealId) {
        setActiveDealId(res.deal_id);
        try {
          const d = await getEscrowDeal(res.deal_id);
          setDealRecord(d);
        } catch {
          // Ignore
        }
      }
    } catch {
      // Non-fatal
    } finally {
      setIsLoadingConsent(false);
    }
  };

  const handleSignConsent = async () => {
    if (!signer || !account) {
      setConsentError('Please connect your MetaMask wallet first.');
      return;
    }
    if (!isRightNetwork) {
      setConsentError(`Please switch to ${getNetworkDisplayName(targetChainId)} before signing.`);
      return;
    }
    const targetId = activeDealId || offerId;
    if (!targetId) {
      setConsentError('No active deal or offer found to sign.');
      return;
    }
    if (versionResolutionError) {
      setConsentError(versionResolutionError);
      return;
    }

    setIsSigningConsent(true);
    setConsentError(null);
    setConsentSuccess(null);

    try {
      const signerBefore = getAddress(await signer.getAddress());
      const isOffer = !activeDealId && Boolean(offerId);
      const challenge = await requestConsentChallenge(targetId, isOffer);

      // Re-fetch persisted deal if it did not exist yet before challenge generation (V3 creates draft deal here)
      let latestDeal = dealRecord;
      if (!latestDeal && offerId) {
        latestDeal = await getEscrowDealByOffer(offerId).catch(() => null);
        if (latestDeal) {
          setDealRecord(latestDeal);
          setActiveDealId(latestDeal.id);
        }
      }

      const expectedChain = latestDeal?.chain_id ?? targetChainId;
      if (chainId !== expectedChain) {
        throw new Error(
          `Wallet chain (${getNetworkDisplayName(chainId)}) does not match agreement chain (${getNetworkDisplayName(expectedChain)}).`
        );
      }

      const trustedDomain = resolveTrustedConsentDomain({
        contractVersion: latestDeal?.contract_version,
        dealContractAddress: latestDeal?.contract_address,
        requireDealContractAddress: Boolean(latestDeal),
        chainId: expectedChain,
        currency: effectiveSymbol,
        tokenAddress: effectiveTokenAddress,
        tokenRegistryV3Address: tokenRegistryRes?.v3_contract_address ?? null,
        hasTokenRegistryResponse: Boolean(tokenRegistryRes),
      });

      const prepared = validateAndPrepareConsentChallenge(
        challenge,
        chainId,
        trustedDomain.expectedVerifyingContract,
        {
          expectedChainId: trustedDomain.expectedChainId,
          contractVersion: trustedDomain.contractVersion,
          requireExplicitVersion: true,
          requireConfiguredContract: true,
          expectedSigner: signerBefore,
          expectedOfferId: offerId || latestDeal?.offer_id,
          expectedDealId: latestDeal?.id,
          expectedAgreementHash: latestDeal?.agreement_hash ?? (effectiveHash || undefined),
          rejectExpired: true,
        }
      );

      if (provider) {
        const net = await provider.getNetwork();
        if (Number(net.chainId) !== trustedDomain.expectedChainId) {
          throw new Error(
            `Wallet network changed (${Number(net.chainId)}) away from required chain (${trustedDomain.expectedChainId}).`
          );
        }
      }
      const signerNow = getAddress(await signer.getAddress());
      if (signerNow.toLowerCase() !== signerBefore.toLowerCase()) {
        throw new Error(
          `Active wallet account changed (${formatAddress(signerNow)}) before signature prompt.`
        );
      }

      const signature = await signer.signTypedData(
        prepared.domain,
        { [prepared.primaryType]: prepared.types[prepared.primaryType] },
        prepared.message
      );

      const postSignAddr = getAddress(await signer.getAddress());
      if (postSignAddr.toLowerCase() !== signerBefore.toLowerCase()) {
        throw new Error('Active wallet account changed during EIP-712 signing. Signature aborted.');
      }

      const verifyRes = await verifyConsentSignature(
        targetId,
        { nonce: challenge.nonce, signature },
        isOffer
      );

      setConsentSuccess(`Agreement cryptographically signed as ${verifyRes.party_role}!`);
      await refreshConsentStatus(targetId, isOffer);
    } catch (err: unknown) {
      const msg =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        (err as Error)?.message ??
        'Failed to cryptographically sign agreement.';
      setConsentError(msg);
    } finally {
      setIsSigningConsent(false);
    }
  };

  const computedDeadlineTs = (() => {
    if (!deadlineDate) return 0;
    try {
      return parseDatetimeLocalToUnixSeconds(deadlineDate, 'delivery_deadline');
    } catch {
      return 0;
    }
  })();
  const effectiveHash = authoritativeHash.trim();

  const handleCopy = (text: string, type: 'hash' | 'tx' | 'dealId') => {
    navigator.clipboard.writeText(text);
    if (type === 'hash') {
      setCopiedHash(true);
      setTimeout(() => setCopiedHash(false), 2000);
    } else if (type === 'tx') {
      setCopiedTx(true);
      setTimeout(() => setCopiedTx(false), 2000);
    } else {
      setCopiedDealId(true);
      setTimeout(() => setCopiedDealId(false), 2000);
    }
  };

  const isSelfDeal =
    account && sellerAddr && isAddress(sellerAddr)
      ? getAddress(account).toLowerCase() === getAddress(sellerAddr).toLowerCase()
      : false;

  const isAddressValid = Boolean(sellerAddr && isAddress(sellerAddr));
  const parsedBaseUnits = (() => {
    try {
      return parseTokenAmountToBaseUnits(amount, effectiveDecimals, { allowZero: false });
    } catch {
      return null;
    }
  })();
  const isAmountValid = Boolean(parsedBaseUnits && parsedBaseUnits.baseUnits > 0n);
  const isDeadlineValid = Boolean(computedDeadlineTs > 0);
  const isHashValid = Boolean(/^0x[0-9a-fA-F]{64}$/.test(effectiveHash));

  const isSellerWalletMismatch = Boolean(
    registeredSellerWallet &&
      isAddressValid &&
      getAddress(sellerAddr).toLowerCase() !== getAddress(registeredSellerWallet).toLowerCase()
  );

  const bothConsented = Boolean(consentStatus?.both_consented);
  const feeBreakdown = (() => {
    if (!parsedBaseUnits || dealRecord?.fee_bps == null) return null;
    try {
      return computeV3FeeBreakdown(parsedBaseUnits.baseUnitsStr, dealRecord.fee_bps, effectiveDecimals);
    } catch {
      return null;
    }
  })();

  const tokenBlockedByRegistry = Boolean(tokenInfo && (!tokenInfo.is_enabled || !tokenInfo.can_fund));
  const insufficientTokenBalance = Boolean(erc20Readiness && !erc20Readiness.hasSufficientBalance);

  const canSubmit =
    hasFundingTarget &&
    isConnected &&
    isRightNetwork &&
    Boolean(signer) &&
    isAddressValid &&
    isAmountValid &&
    isDeadlineValid &&
    isHashValid &&
    !isLoadingAgreement &&
    !agreementError &&
    !isLoadingPayload &&
    !isSelfDeal &&
    bothConsented &&
    isContractConfigured &&
    !versionResolutionError &&
    !tokenBlockedByRegistry &&
    !insufficientTokenBalance &&
    step === 'form';

  const executeBackendVerification = async (
    dealIdToVerify: string,
    txHashToVerify: string,
    resultSnapshot?: FundDealResult | FundDealWithConsentResult
  ) => {
    setStep('verifying_backend');
    setVerificationError(null);
    try {
      const verified = await verifyFunding(dealIdToVerify, txHashToVerify);
      setVerifiedDeal(verified);
      setDealRecord(verified);
      setStep('verified');
      const finalResult = resultSnapshot ?? confirmedResult;
      if (onSuccess && finalResult) {
        onSuccess({ onChain: finalResult, deal: verified });
      }
    } catch (err: unknown) {
      const msg =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        (err as Error)?.message ??
        'Backend failed to verify on-chain funding transaction.';
      setVerificationError(msg);
      setStep('verification_failed');
    }
  };

  const handleFund = async () => {
    if (inFlightSubmitRef.current) return;
    if (!hasFundingTarget) {
      setErrorMessage('Select an accepted offer to establish canonical agreement terms before funding escrow.');
      return;
    }
    if (versionResolutionError) {
      setErrorMessage(versionResolutionError);
      return;
    }
    if (!signer || !account) {
      setErrorMessage('Please connect your MetaMask wallet first.');
      return;
    }
    if (!isRightNetwork) {
      setErrorMessage(`Please switch to ${getNetworkDisplayName(targetChainId)}.`);
      return;
    }
    if (isSelfDeal) {
      setErrorMessage('Buyer and seller wallet cannot be identical (SelfDeal).');
      return;
    }
    if (!consentStatus?.both_consented) {
      setErrorMessage('Both buyer and seller must cryptographically consent before escrow funding can proceed.');
      return;
    }

    inFlightSubmitRef.current = true;
    try {
      setErrorMessage(null);
      setVerificationError(null);

      if (!isWalletVerified) {
        const verified = await verifyWalletOwnership(targetChainId);
        if (!verified) {
          setErrorMessage('Cryptographic wallet ownership verification (SIWE) is required before funding escrow.');
          return;
        }
      }

      let targetDealId = activeDealId;
      let latestDeal = dealRecord;
      if (!targetDealId && offerId) {
        try {
          latestDeal = await createEscrowDeal({
            offer_id: offerId,
            currency: effectiveSymbol,
          });
          targetDealId = latestDeal.id;
          setDealRecord(latestDeal);
          setActiveDealId(latestDeal.id);
        } catch (dealErr: unknown) {
          setErrorMessage(
            (dealErr as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
              'Failed to create backend escrow deal record.'
          );
          setStep('blockchain_error');
          return;
        }
      }

      if (!targetDealId) {
        setErrorMessage('Valid backend deal ID is required for dual-consent funding.');
        return;
      }

      if (!isContractConfigured || !resolvedContractAddr) {
        setErrorMessage(
          `CipherTradeEscrow${targetVersion.toUpperCase()} is not configured for ${getNetworkDisplayName(targetChainId)}.`
        );
        return;
      }

      setIsLoadingPayload(true);
      let fundingPayload;
      try {
        fundingPayload = await getContractFundingPayload(targetDealId);
      } catch (payloadErr: unknown) {
        setErrorMessage(
          (payloadErr as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
            (payloadErr as Error)?.message ??
            'Failed to retrieve contract funding payload from backend.'
        );
        setStep('blockchain_error');
        return;
      } finally {
        setIsLoadingPayload(false);
      }

      const payloadTokenAddr =
        'token' in fundingPayload.agreement ? fundingPayload.agreement.token : effectiveTokenAddress;
      const payloadAmountStr = fundingPayload.agreement.amount;
      const contractToCall =
        targetVersion === 'v3'
          ? assertTrustedV3ContractAddress(
              fundingPayload.contract_address,
              targetChainId,
              undefined,
              latestDeal
            )
          : fundingPayload.contract_address || resolvedContractAddr;

      // ERC-20 balance + USDT-safe allowance step before funding (spender verified against trusted contract first)
      if (!isNativeEth && payloadTokenAddr && payloadTokenAddr.toLowerCase() !== ETH_SENTINEL_ADDRESS.toLowerCase()) {
        setStep('approving_erc20');
        setApprovalStage('Checking token allowance...');
        await ensureErc20AllowanceWithUsdtReset({
          tokenAddress: payloadTokenAddr,
          spenderAddress: contractToCall,
          requiredAmount: payloadAmountStr,
          signer,
          expectedChainId: targetChainId,
          forceZeroResetWhenNonZero: true,
          onStatus: (stage) => {
            if (stage === 'checking') setApprovalStage(`Checking ${effectiveSymbol} allowance...`);
            if (stage === 'reset_pending') setApprovalStage(`Resetting prior ${effectiveSymbol} allowance to 0 (USDT safety)...`);
            if (stage === 'reset_confirmed') setApprovalStage(`Zero-reset confirmed! Approving exact ${effectiveSymbol} amount...`);
            if (stage === 'approve_pending') setApprovalStage(`Awaiting ${effectiveSymbol} approval confirmation...`);
            if (stage === 'approve_confirmed') setApprovalStage(`${effectiveSymbol} allowance confirmed.`);
          },
        });
      }

      setStep('awaiting_signature');

      const agreementVer =
        latestDeal?.agreement_version ??
        ('agreementVersion' in fundingPayload.agreement ? Number(fundingPayload.agreement.agreementVersion) : 1);

      let onChainResult: FundDealWithConsentResult;
      if (targetVersion === 'v3' && agreementVer > 1) {
        // Amended pre-registered agreement: Path B fundRegisteredDeal(dealUuidHash)
        const regRes = await fundRegisteredDealV3({
          dealId: targetDealId,
          contractAddress: contractToCall,
          chainId: targetChainId,
          tokenAddress: payloadTokenAddr || ETH_SENTINEL_ADDRESS,
          amountBaseUnits: payloadAmountStr,
          signer,
          dealIdentity: latestDeal,
          onTxSubmitted: (txHash) => {
            setPendingTxHash(txHash);
            setStep('pending_tx');
          },
        });
        onChainResult = {
          txHash: regRes.txHash,
          chainDealId: regRes.chainDealId,
          blockNumber: regRes.blockNumber,
          buyer: account,
          seller: fundingPayload.agreement.seller,
          amountWei: BigInt(payloadAmountStr),
          amountEth: formatTokenUnitsExact(payloadAmountStr, effectiveDecimals),
          agreementHash: fundingPayload.agreement.agreementHash,
          dealUuid: targetDealId,
          contractAddress: contractToCall,
          tokenAddress: payloadTokenAddr,
          agreementVersion: agreementVer,
        };
      } else {
        onChainResult = await fundEscrowDealWithConsent(
          fundingPayload,
          signer,
          (txHash: string) => {
            setPendingTxHash(txHash);
            setStep('pending_tx');
          },
          {
            chainId: targetChainId,
            tokenDecimals: effectiveDecimals,
          }
        );
      }

      setConfirmedResult(onChainResult);
      await executeBackendVerification(targetDealId, onChainResult.txHash, onChainResult);
    } catch (err: unknown) {
      setErrorMessage(formatContractError(err));
      setStep('blockchain_error');
    } finally {
      inFlightSubmitRef.current = false;
    }
  };

  const handleRetryVerification = async () => {
    if (!activeDealId || !confirmedResult) return;
    await executeBackendVerification(activeDealId, confirmedResult.txHash);
  };

  return (
    <Modal open={open} onClose={onClose} title={`Fund ${targetVersion.toUpperCase()} Escrow & Verify On-Chain`} size="lg">
      <div className="space-y-5 text-slate-200">
        {!isConnected && (
          <div className="p-4 rounded-lg bg-blue-900/20 border border-blue-500/30 flex items-center justify-between gap-4">
            <div className="flex items-center gap-3">
              <Wallet className="w-5 h-5 text-blue-400 shrink-0" />
              <div className="text-sm">
                <p className="font-medium text-white">MetaMask Wallet Required</p>
                <p className="text-slate-400">Connect your wallet to sign consent and fund escrow.</p>
              </div>
            </div>
            <Button size="sm" onClick={connectWallet} leftIcon={<Wallet className="w-4 h-4" />}>
              Connect
            </Button>
          </div>
        )}

        {isConnected && !isRightNetwork && (
          <div className="p-4 rounded-lg bg-amber-900/20 border border-amber-500/30 flex items-center justify-between gap-4">
            <div className="flex items-center gap-3">
              <AlertTriangle className="w-5 h-5 text-amber-400 shrink-0" />
              <div className="text-sm">
                <p className="font-medium text-white">Wrong Network (Active: {chainId})</p>
                <p className="text-slate-400">
                  Switch to {getNetworkDisplayName(targetChainId)} for this {targetVersion.toUpperCase()} deal.
                </p>
              </div>
            </div>
            <Button size="sm" variant="secondary" onClick={() => switchToChain(targetChainId)}>
              Switch Network
            </Button>
          </div>
        )}

        {isConnected && isRightNetwork && !isWalletVerified && (
          <div className="p-3.5 rounded-lg bg-blue-950/40 border border-blue-500/40 flex items-center justify-between gap-3 text-xs">
            <div className="flex items-center gap-2.5 text-blue-200">
              <ShieldAlert className="w-4 h-4 text-blue-400 shrink-0" />
              <div>
                <p className="font-semibold text-white">Wallet Ownership Not Verified</p>
                <p className="text-slate-400">Sign an EIP-4361 SIWE challenge to link this wallet address.</p>
              </div>
            </div>
            <Button
              size="sm"
              variant="secondary"
              onClick={() => verifyWalletOwnership(targetChainId)}
              leftIcon={<Shield className="w-3.5 h-3.5" />}
            >
              Verify Wallet
            </Button>
          </div>
        )}

        {step === 'form' && (
          <div className="space-y-4">
            <div className="px-3.5 py-2.5 rounded-lg bg-slate-900/60 border border-slate-800 text-xs text-slate-400 flex items-center justify-between">
              <span>
                Target Contract ({targetVersion.toUpperCase()} • {getNetworkDisplayName(targetChainId)}):
              </span>
              <span className="font-mono text-cyan-400">
                {isContractConfigured ? formatAddress(resolvedContractAddr) : 'Not Configured'}
              </span>
            </div>

            {!hasFundingTarget && (
              <div className="p-3 rounded-lg bg-amber-950/40 border border-amber-500/30 text-amber-200 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>
                  Direct funding requires an accepted seller offer and canonical agreement terms. Open Received Offers and accept an offer first.
                </span>
              </div>
            )}

            {versionResolutionError && (
              <div className="p-3 rounded-lg bg-red-950/40 border border-red-500/30 text-red-300 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{versionResolutionError}</span>
              </div>
            )}

            {tokenBlockedByRegistry && (
              <div className="p-3 rounded-lg bg-red-950/40 border border-red-500/30 text-red-300 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>
                  {effectiveSymbol} funding is currently disabled by the token registry
                  {tokenInfo?.verification_failure_reason ? `: ${tokenInfo.verification_failure_reason}` : '.'}
                </span>
              </div>
            )}

            {/* Seller Address */}
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="block text-sm font-medium text-slate-300">
                  Seller Wallet Address (Recipient) *
                </label>
                {checkingSellerWallet ? (
                  <span className="text-xs text-slate-400 flex items-center gap-1">
                    <Spinner size="sm" /> Checking registered wallet...
                  </span>
                ) : registeredSellerWallet ? (
                  <span className="text-xs text-green-400 flex items-center gap-1">
                    <Check className="w-3.5 h-3.5" /> Registered profile wallet
                  </span>
                ) : null}
              </div>
              <Input
                placeholder="0x..."
                value={sellerAddr}
                onChange={(e) => setSellerAddr(e.target.value.trim())}
                error={
                  sellerAddr && !isAddressValid
                    ? 'Invalid Ethereum address format'
                    : isSelfDeal
                      ? 'Seller address cannot match your connected buyer address'
                      : isSellerWalletMismatch
                        ? `Warning: Differs from seller profile wallet (${formatAddress(registeredSellerWallet)})`
                        : undefined
                }
              />
            </div>

            {/* Amount and Deadline */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div>
                <label className="block text-sm font-medium text-slate-300 mb-1.5">
                  Escrow Amount ({effectiveSymbol}, {effectiveDecimals} decimals) *
                </label>
                <Input
                  type="text"
                  inputMode="decimal"
                  placeholder={effectiveSymbol === 'ETH' ? '0.5' : '100.00'}
                  value={amount}
                  onChange={(e) => setAmount(e.target.value)}
                  leftElement={<Coins className="w-4 h-4 text-cyan-400" />}
                  error={amount && !isAmountValid ? `Enter positive ${effectiveSymbol} amount (max ${effectiveDecimals} decimals)` : undefined}
                  hint={
                    parsedBaseUnits
                      ? `Exact base units: ${parsedBaseUnits.baseUnitsStr}`
                      : 'Base-unit precision enforced via BigInt'
                  }
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-slate-300 mb-1.5">Delivery Deadline *</label>
                <Input
                  type="datetime-local"
                  value={deadlineDate}
                  onChange={(e) => setDeadlineDate(e.target.value)}
                  leftElement={<Clock className="w-4 h-4 text-blue-400" />}
                  hint={isDeadlineValid ? `Unix: ${computedDeadlineTs}` : 'Delivery deadline'}
                />
              </div>
            </div>

            {/* V3 Fee & ERC-20 Allowance Status */}
            {feeBreakdown && (
              <div className="p-3 rounded-lg bg-slate-900/50 border border-slate-800 text-xs grid grid-cols-3 gap-2">
                <div>
                  <span className="text-slate-400 block">Protocol Fee ({feeBreakdown.feePercentFormatted})</span>
                  <span className="font-mono text-slate-200">{feeBreakdown.feeFormatted} {effectiveSymbol}</span>
                </div>
                <div>
                  <span className="text-slate-400 block">Seller Net Payout</span>
                  <span className="font-mono text-emerald-300">{feeBreakdown.netSellerFormatted} {effectiveSymbol}</span>
                </div>
                <div>
                  <span className="text-slate-400 block">Agreement Version</span>
                  <span className="font-mono text-cyan-300">v{dealRecord?.agreement_version ?? 1}</span>
                </div>
              </div>
            )}

            {!isNativeEth && erc20Readiness && (
              <div
                className={`p-3 rounded-lg border text-xs space-y-1 ${
                  !erc20Readiness.hasSufficientBalance
                    ? 'bg-red-950/30 border-red-500/30 text-red-300'
                    : erc20Readiness.needsZeroReset
                      ? 'bg-amber-950/30 border-amber-500/30 text-amber-200'
                      : erc20Readiness.needsApproval
                        ? 'bg-blue-950/30 border-blue-500/30 text-blue-200'
                        : 'bg-emerald-950/30 border-emerald-500/30 text-emerald-300'
                }`}
              >
                <div className="flex justify-between">
                  <span>Wallet {effectiveSymbol} Balance:</span>
                  <span className="font-mono">
                    {formatTokenUnitsExact(erc20Readiness.balance, effectiveDecimals)} {effectiveSymbol}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span>Current Escrow Allowance:</span>
                  <span className="font-mono">
                    {formatTokenUnitsExact(erc20Readiness.allowance, effectiveDecimals)} {effectiveSymbol}
                  </span>
                </div>
                {!erc20Readiness.hasSufficientBalance ? (
                  <p className="font-medium pt-1">Insufficient {effectiveSymbol} wallet balance for this deal.</p>
                ) : erc20Readiness.needsZeroReset ? (
                  <p className="pt-1">
                    Existing nonzero allowance detected — USDT-safe two-step reset (approve 0 → approve{' '}
                    {amount}) will run automatically before funding.
                  </p>
                ) : erc20Readiness.needsApproval ? (
                  <p className="pt-1">ERC-20 approval will be requested automatically before funding.</p>
                ) : (
                  <p className="pt-1">Sufficient {effectiveSymbol} allowance ready.</p>
                )}
              </div>
            )}

            {/* Agreement Hash */}
            <div className="space-y-2">
              <div className="flex items-center justify-between text-sm">
                <label className="font-medium text-slate-300">Agreement Hash (Authoritative)</label>
                <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">
                  Canonical v{dealRecord?.agreement_version ?? 1}
                </span>
              </div>

              {isLoadingAgreement ? (
                <div className="p-3 rounded-lg bg-slate-900/80 border border-slate-800 text-xs text-slate-400 flex items-center gap-2">
                  <Spinner size="sm" />
                  <span>Computing canonical agreement hash...</span>
                </div>
              ) : agreementError ? (
                <div className="p-3 rounded-lg bg-rose-950/30 border border-rose-800/50 text-xs text-rose-300">
                  {agreementError}
                </div>
              ) : (
                <div className="p-3 rounded-lg bg-slate-900/80 border border-slate-800 flex items-center justify-between gap-2">
                  <div className="truncate font-mono text-xs text-emerald-300/90" title={effectiveHash}>
                    {effectiveHash || 'No agreement hash available'}
                  </div>
                  {effectiveHash && (
                    <button
                      type="button"
                      onClick={() => handleCopy(effectiveHash, 'hash')}
                      className="p-1.5 text-slate-400 hover:text-white rounded hover:bg-slate-800 shrink-0"
                    >
                      {copiedHash ? <Check className="w-4 h-4 text-emerald-400" /> : <Copy className="w-4 h-4" />}
                    </button>
                  )}
                </div>
              )}
            </div>

            {/* Cryptographic Agreement Consent */}
            <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800 space-y-3">
              <div className="flex items-center justify-between text-sm">
                <div className="flex items-center gap-2">
                  <ShieldCheck className="w-4 h-4 text-cyan-400" />
                  <span className="font-medium text-slate-200">Bilateral EIP-712 Consent</span>
                </div>
                <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-cyan-500/10 text-cyan-400 border border-cyan-500/20">
                  {targetVersion === 'v3' ? 'V3 16-Field EIP-712' : 'V2 EIP-712'}
                </span>
              </div>

              <div className="grid grid-cols-2 gap-3 pt-1">
                <div
                  className={`p-3 rounded-lg border text-xs flex items-center justify-between ${
                    consentStatus?.buyer_consented
                      ? 'bg-emerald-950/20 border-emerald-500/30 text-emerald-300'
                      : 'bg-slate-950/40 border-slate-800 text-slate-400'
                  }`}
                >
                  <div>
                    <p className="font-semibold text-slate-200">Buyer Consent</p>
                    <p className="text-[11px] text-slate-400 truncate max-w-[120px]">
                      {consentStatus?.buyer_consent?.wallet_address
                        ? formatAddress(consentStatus.buyer_consent.wallet_address)
                        : 'Pending signature'}
                    </p>
                  </div>
                  <span className="text-[11px] font-medium">
                    {consentStatus?.buyer_consented ? 'Signed' : 'Pending'}
                  </span>
                </div>

                <div
                  className={`p-3 rounded-lg border text-xs flex items-center justify-between ${
                    consentStatus?.seller_consented
                      ? 'bg-emerald-950/20 border-emerald-500/30 text-emerald-300'
                      : 'bg-slate-950/40 border-slate-800 text-slate-400'
                  }`}
                >
                  <div>
                    <p className="font-semibold text-slate-200">Seller Consent</p>
                    <p className="text-[11px] text-slate-400 truncate max-w-[120px]">
                      {consentStatus?.seller_consent?.wallet_address
                        ? formatAddress(consentStatus.seller_consent.wallet_address)
                        : 'Pending signature'}
                    </p>
                  </div>
                  <span className="text-[11px] font-medium">
                    {consentStatus?.seller_consented ? 'Signed' : 'Pending'}
                  </span>
                </div>
              </div>

              {consentError && (
                <div className="p-3 rounded-lg bg-rose-950/30 border border-rose-800/50 text-xs text-rose-300 flex items-center gap-2">
                  <AlertCircle className="w-4 h-4 text-rose-400 shrink-0" />
                  <span>{consentError}</span>
                </div>
              )}
              {consentSuccess && (
                <div className="p-3 rounded-lg bg-emerald-950/30 border border-emerald-800/50 text-xs text-emerald-300 flex items-center gap-2">
                  <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
                  <span>{consentSuccess}</span>
                </div>
              )}

              {hasFundingTarget && (!consentStatus?.buyer_consented || !consentStatus?.seller_consented) && (
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  className="w-full justify-center"
                  onClick={handleSignConsent}
                  disabled={Boolean(versionResolutionError)}
                  loading={isSigningConsent || isLoadingConsent}
                  leftIcon={<ShieldCheck className="w-4 h-4 text-cyan-400" />}
                >
                  Review & Sign Agreement (EIP-712)
                </Button>
              )}
            </div>

            <div className="flex justify-end gap-3 pt-2">
              <Button variant="secondary" onClick={onClose}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={handleFund}
                disabled={!canSubmit}
                leftIcon={<ShieldCheck className="w-4 h-4" />}
              >
                {!bothConsented
                  ? 'Both Consents Required'
                  : erc20Readiness?.needsApproval
                    ? `Approve & Fund ${effectiveSymbol}`
                    : `Deposit & Fund ${effectiveSymbol}`}
              </Button>
            </div>
          </div>
        )}

        {step === 'approving_erc20' && (
          <div className="py-8 flex flex-col items-center justify-center text-center space-y-4">
            <Spinner size="lg" />
            <div>
              <h3 className="text-lg font-semibold text-white">ERC-20 Token Approval</h3>
              <p className="text-sm text-slate-400 max-w-md mt-1">
                {approvalStage || `Approving ${effectiveSymbol} allowance for CipherTradeEscrowV3...`}
              </p>
            </div>
          </div>
        )}

        {step === 'awaiting_signature' && (
          <div className="py-8 flex flex-col items-center justify-center text-center space-y-4">
            <div className="relative">
              <Spinner size="lg" />
              <Wallet className="w-5 h-5 text-blue-400 absolute inset-0 m-auto" />
            </div>
            <div>
              <h3 className="text-lg font-semibold text-white">Awaiting MetaMask Confirmation</h3>
              <p className="text-sm text-slate-400 max-w-sm mt-1">
                Approve the {targetVersion.toUpperCase()} funding transaction in MetaMask.
              </p>
            </div>
            <div className="p-3 rounded-lg bg-blue-900/20 border border-blue-500/20 text-xs text-blue-300 max-w-md">
              Amount to lock: <span className="font-bold text-white">{amount} {effectiveSymbol}</span>
            </div>
          </div>
        )}

        {step === 'pending_tx' && (
          <div className="py-8 flex flex-col items-center justify-center text-center space-y-4">
            <Spinner size="lg" />
            <div>
              <h3 className="text-lg font-semibold text-white">Transaction Submitted</h3>
              <p className="text-sm text-slate-400 max-w-sm mt-1">
                Waiting for on-chain confirmation on {getNetworkDisplayName(targetChainId)}...
              </p>
            </div>
            {pendingTxHash && (
              <div className="p-3 rounded-lg bg-slate-900/80 border border-slate-800 flex items-center justify-between gap-3 max-w-md w-full">
                <div className="truncate font-mono text-xs text-slate-300">Tx: {pendingTxHash}</div>
                <button
                  type="button"
                  onClick={() => handleCopy(pendingTxHash, 'tx')}
                  className="p-1.5 text-slate-400 hover:text-white rounded hover:bg-slate-800 shrink-0"
                >
                  {copiedTx ? <Check className="w-4 h-4 text-green-400" /> : <Copy className="w-4 h-4" />}
                </button>
              </div>
            )}
          </div>
        )}

        {step === 'verifying_backend' && (
          <div className="py-8 flex flex-col items-center justify-center text-center space-y-4">
            <div className="relative">
              <Spinner size="lg" />
              <Database className="w-5 h-5 text-blue-400 animate-pulse absolute inset-0 m-auto" />
            </div>
            <div>
              <h3 className="text-lg font-semibold text-white">Verifying with Backend</h3>
              <p className="text-sm text-slate-400 max-w-sm mt-1">
                Transaction confirmed on-chain! Independently verifying receipt and logs against {targetVersion.toUpperCase()}...
              </p>
            </div>
          </div>
        )}

        {step === 'verified' && confirmedResult && (
          <div className="py-4 space-y-5">
            <div className="flex flex-col items-center text-center space-y-2">
              <div className="w-12 h-12 rounded-full bg-green-500/20 border border-green-500/40 flex items-center justify-center text-green-400">
                <CheckCircle2 className="w-7 h-7" />
              </div>
              <h3 className="text-xl font-bold text-white">Escrow Funded & Verified!</h3>
            </div>
            <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800 space-y-2 text-xs">
              <div className="flex justify-between">
                <span className="text-slate-400">On-Chain Deal ID:</span>
                <span className="font-mono font-bold text-cyan-400">#{confirmedResult.chainDealId}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">Locked Amount:</span>
                <span className="font-semibold text-white">
                  {confirmedResult.amountEth} {effectiveSymbol}
                </span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">Backend State:</span>
                <span className="text-emerald-400 font-semibold">{verifiedDeal?.on_chain_state || 'FUNDED'}</span>
              </div>
              {activeDealId && (
                <div className="flex items-center justify-between pt-1">
                  <span className="text-slate-400">Deal UUID:</span>
                  <button
                    type="button"
                    onClick={() => handleCopy(activeDealId, 'dealId')}
                    className="font-mono text-slate-300 hover:text-white flex items-center gap-1"
                  >
                    {activeDealId.slice(0, 12)}...
                    {copiedDealId ? <Check className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                  </button>
                </div>
              )}
            </div>
            <div className="flex justify-end">
              <Button variant="primary" onClick={onClose} leftIcon={<ArrowRight className="w-4 h-4" />}>
                Done
              </Button>
            </div>
          </div>
        )}

        {step === 'verification_failed' && confirmedResult && (
          <div className="py-4 space-y-4">
            <div className="p-3 rounded-lg bg-amber-950/40 border border-amber-500/20 text-amber-200 text-xs">
              <p className="font-semibold mb-1">On-Chain Confirmed — Backend Verification Retry Needed</p>
              <p className="font-mono text-amber-300/90">{verificationError}</p>
            </div>
            <div className="flex justify-end gap-3">
              <Button variant="secondary" onClick={onClose}>
                Close
              </Button>
              <Button variant="primary" onClick={handleRetryVerification} leftIcon={<RefreshCw className="w-4 h-4" />}>
                Retry Backend Verification
              </Button>
            </div>
          </div>
        )}

        {step === 'blockchain_error' && (
          <div className="py-6 space-y-5">
            <div className="flex flex-col items-center text-center space-y-2">
              <div className="w-12 h-12 rounded-full bg-red-500/20 border border-red-500/40 flex items-center justify-center text-red-400">
                <AlertCircle className="w-7 h-7" />
              </div>
              <h3 className="text-lg font-semibold text-white">Transaction Failed</h3>
              <p className="text-sm text-red-300/90 max-w-md bg-red-950/40 border border-red-500/20 rounded-lg p-3">
                {errorMessage || 'An error occurred while funding the escrow deal.'}
              </p>
            </div>
            <div className="flex justify-end gap-3 pt-2">
              <Button variant="secondary" onClick={onClose}>
                Close
              </Button>
              <Button variant="primary" onClick={() => setStep('form')} leftIcon={<RefreshCw className="w-4 h-4" />}>
                Try Again
              </Button>
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}
