import { useState, useEffect, useCallback, useRef } from 'react';
import { getAddress, type JsonRpcSigner } from 'ethers';
import {
  Shield,
  Clock,
  User,
  Hash,
  AlertTriangle,
  CheckCircle2,
  Copy,
  RefreshCw,
  AlertCircle,
  FileText,
  Tag,
  History,
  ExternalLink,
} from 'lucide-react';
import { Modal } from '../ui/Modal';
import { Button } from '../ui/Button';
import { Badge } from '../ui/Badge';
import { Spinner } from '../ui/Spinner';
import { Input } from '../ui/Input';
import { useWallet } from '../../context/WalletContext';
import {
  cancelExpiredOnChain,
  confirmDeliveryOnChain,
  extendDeliveryDeadlineV3,
  formatContractError,
  raiseDisputeOnChain,
  refundBuyerOnChain,
  registerAgreementAmendmentV3,
  registerInitialAgreementV3,
  withdrawPaymentOnChain,
  type CommercialAgreementV3Payload,
} from '../../services/contractService';
import {
  buildEscrowDealDisplayModel,
  confirmAmendmentRegistration,
  confirmDeadlineExtension,
  evaluateTransactionModalSync,
  formatDealDeadlineDisplay,
  getAgreementHistory,
  getAmendmentRegistrationPayload,
  getContractFundingPayload,
  getDeadlineExtensionPayload,
  getExactDealDeadlineBigInt,
  getEscrowDeal,
  isUnixDeadlinePassed,
  proposeAmendment,
  requestAmendmentChallenge,
  requestDeadlineExtensionChallenge,
  resolveTrustedConsentDomain,
  syncDealState,
  validateAndPrepareConsentChallenge,
  verifyAmendmentConsent,
  verifyDeadlineExtensionConsent,
  type TransactionModalSyncState,
} from '../../services/escrowService';
import {
  formatTokenUnitsExact,
  formatUnixSecondsToDatetimeLocal,
  formatUnixTimestampDisplay,
  parseDatetimeLocalToUnixSeconds,
  parseTokenAmountToBaseUnits,
  parseUnixTimestamp,
} from '../../utils/numeric';
import { formatExplorerTxUrl, getNetworkDisplayName } from '../../utils/wallet';
import type {
  AgreementLifecycleHistory,
  DealContractIdentity,
  EscrowState,
  EscrowTransaction,
} from '../../types';

interface TransactionDetailModalProps {
  open: boolean;
  onClose: () => void;
  deal: EscrowTransaction | null;
  viewerRole: 'buyer' | 'seller';
  onDealUpdated?: (updated: EscrowTransaction) => void;
}

export function TransactionDetailModal({
  open,
  onClose,
  deal,
  viewerRole,
  onDealUpdated,
}: TransactionDetailModalProps) {
  const {
    account,
    chainId,
    defaultChainId,
    isConnected,
    provider,
    signer,
    formatAddress,
    connectWallet,
    switchToChain,
  } = useWallet();

  const [currentDeal, setCurrentDeal] = useState<EscrowTransaction | null>(deal);
  const [nowSeconds, setNowSeconds] = useState<number>(() => Math.floor(Date.now() / 1000));
  const [activeTab, setActiveTab] = useState<'overview' | 'lifecycle'>('overview');
  const [loadingAction, setLoadingAction] = useState<string | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // V3 Amendment & Deadline Extension state
  const [history, setHistory] = useState<AgreementLifecycleHistory | null>(null);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [amendAmountInput, setAmendAmountInput] = useState('');
  const [amendDeadlineInput, setAmendDeadlineInput] = useState('');
  const [extDeadlineInput, setExtDeadlineInput] = useState('');

  const inFlightRef = useRef(false);
  const modalSyncStateRef = useRef<TransactionModalSyncState>({
    wasOpen: false,
    prevDealId: null,
    prevDeadlineExact: null,
  });

  // Synchronize prop deal into local state via effect (never during render).
  // Reopening refreshes clock & resets UI; in-place updates on the same open deal preserve activeTab & actionSuccess.
  useEffect(() => {
    const plan = evaluateTransactionModalSync(modalSyncStateRef.current, open, deal);
    modalSyncStateRef.current = plan.nextState;
    if (plan.mode === 'closed' || plan.mode === 'noop') return;

    setCurrentDeal(deal);
    if (plan.refreshClock) {
      setNowSeconds(Math.floor(Date.now() / 1000));
    }
    if (plan.resetTabAndMessages) {
      setActionError(null);
      setActionSuccess(null);
      setActiveTab('overview');
    }
    if (plan.updateDefaultDeadlines && deal) {
      const dlExact = getExactDealDeadlineBigInt(deal);
      if (dlExact !== null && dlExact <= 8_640_000_000_000n - 86400n) {
        try {
          setExtDeadlineInput(formatUnixSecondsToDatetimeLocal(dlExact + 86400n, 'new_deadline'));
          setAmendDeadlineInput(formatUnixSecondsToDatetimeLocal(dlExact + 3600n, 'delivery_deadline'));
        } catch {
          setExtDeadlineInput('');
          setAmendDeadlineInput('');
        }
      } else {
        setExtDeadlineInput('');
        setAmendDeadlineInput('');
      }
    }
  }, [open, deal]);

  const loadHistory = useCallback(async (dealIdToLoad: string) => {
    setLoadingHistory(true);
    try {
      const hist = await getAgreementHistory(dealIdToLoad);
      setHistory(hist);
    } catch {
      setHistory(null);
    } finally {
      setLoadingHistory(false);
    }
  }, []);

  useEffect(() => {
    if (open && currentDeal?.id && currentDeal.contract_version === 'v3') {
      loadHistory(currentDeal.id);
    } else {
      setHistory(null);
    }
  }, [open, currentDeal?.id, currentDeal?.contract_version, loadHistory]);

  if (!open || !currentDeal) return null;

  const display = buildEscrowDealDisplayModel(currentDeal);
  const dealChainId = currentDeal.chain_id ?? defaultChainId;
  const isV3 = currentDeal.contract_version === 'v3';
  const isDeadlinePassed = isUnixDeadlinePassed(nowSeconds, currentDeal);
  const deadlineDisplayStr = formatDealDeadlineDisplay(currentDeal, 'locale');
  const createdDate = new Date(currentDeal.created_at);
  const explorerUrl = currentDeal.fund_tx_hash
    ? formatExplorerTxUrl(currentDeal.chain_id, currentDeal.fund_tx_hash)
    : null;

  const copyToClipboard = (text: string, key: string) => {
    navigator.clipboard.writeText(text);
    setCopiedKey(key);
    setTimeout(() => setCopiedKey(null), 2000);
  };

  const getStatusBadge = (state: EscrowState | null) => {
    switch (state) {
      case 'FUNDED':
        return <Badge variant="electric">FUNDED</Badge>;
      case 'CONFIRMED':
        return <Badge variant="info">CONFIRMED</Badge>;
      case 'RELEASED':
        return <Badge variant="success">RELEASED</Badge>;
      case 'REFUNDED':
        return <Badge variant="warning">REFUNDED</Badge>;
      case 'CANCELLED':
        return <Badge variant="default">CANCELLED</Badge>;
      case 'DISPUTED':
        return <Badge variant="danger">DISPUTED</Badge>;
      case 'RESOLVED':
        return <Badge variant="success">RESOLVED</Badge>;
      default:
        return <Badge variant="warning">PRE-FUNDING / PENDING</Badge>;
    }
  };

  const handleSync = async () => {
    try {
      setSyncing(true);
      setActionError(null);
      const updated = await syncDealState(currentDeal.id);
      setCurrentDeal(updated);
      onDealUpdated?.(updated);
      setActionSuccess('Deal state successfully synchronized from the blockchain.');
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to sync state from blockchain.'
      );
    } finally {
      setSyncing(false);
    }
  };

  const verifyWalletAndChain = async (): Promise<boolean> => {
    if (!isConnected) {
      await connectWallet();
      return false;
    }
    if (chainId !== dealChainId) {
      await switchToChain(dealChainId);
      return false;
    }
    if (!signer) {
      setActionError('Wallet signer not found. Please reconnect MetaMask.');
      return false;
    }
    if (viewerRole === 'buyer' && currentDeal.buyer_wallet_address) {
      if (account && account.toLowerCase() !== currentDeal.buyer_wallet_address.toLowerCase()) {
        setActionError(
          `Connected wallet (${formatAddress(account)}) does not match buyer wallet (${formatAddress(currentDeal.buyer_wallet_address)}).`
        );
        return false;
      }
    }
    if (viewerRole === 'seller' && currentDeal.seller_wallet_address) {
      if (account && account.toLowerCase() !== currentDeal.seller_wallet_address.toLowerCase()) {
        setActionError(
          `Connected wallet (${formatAddress(account)}) does not match seller wallet (${formatAddress(currentDeal.seller_wallet_address)}).`
        );
        return false;
      }
    }
    return true;
  };

  const executeContractAction = async (
    actionName: string,
    actionFn: (
      chainDealId: number,
      signerInstance: JsonRpcSigner,
      contractIdentity?: string | DealContractIdentity,
      options?: { chainId?: number }
    ) => Promise<string>,
    successMsg: string
  ) => {
    if (inFlightRef.current) return;
    if (!(await verifyWalletAndChain()) || !signer) return;
    if (currentDeal.chain_deal_id === null || currentDeal.chain_deal_id === undefined) {
      setActionError('This deal does not have a linked on-chain deal ID.');
      return;
    }

    inFlightRef.current = true;
    try {
      setLoadingAction(actionName);
      setActionError(null);
      setActionSuccess(null);

      const contractIdentity: DealContractIdentity = {
        contract_address: currentDeal.contract_address,
        contract_version: currentDeal.contract_version,
        chain_id: dealChainId,
      };

      const txHash = await actionFn(currentDeal.chain_deal_id, signer, contractIdentity, {
        chainId: dealChainId,
      });

      let updatedDeal: EscrowTransaction;
      try {
        updatedDeal = await syncDealState(currentDeal.id);
      } catch {
        updatedDeal = currentDeal;
      }

      setCurrentDeal(updatedDeal);
      onDealUpdated?.(updatedDeal);
      setActionSuccess(`${successMsg} (Tx: ${txHash.slice(0, 10)}...${txHash.slice(-8)})`);
    } catch (err: unknown) {
      setActionError(formatContractError(err));
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  // ─── V3 Pre-Funding Amendment Handlers ─────────────────────────────────────

  const handleProposeAmendment = async () => {
    if (inFlightRef.current) return;
    setActionError(null);
    setActionSuccess(null);
    try {
      inFlightRef.current = true;
      setLoadingAction('proposeAmendment');

      let baseUnits: string | undefined;
      let decimalStr: string | undefined;
      if (amendAmountInput.trim()) {
        const decs = display.tokenDecimals ?? 18;
        const parsed = parseTokenAmountToBaseUnits(amendAmountInput, decs, { allowZero: false });
        baseUnits = parsed.baseUnitsStr;
        decimalStr = formatTokenUnitsExact(parsed.baseUnits, decs);
      }

      let newDl: number | undefined;
      if (amendDeadlineInput) {
        const ts = parseDatetimeLocalToUnixSeconds(amendDeadlineInput, 'delivery_deadline');
        newDl = Number(parseUnixTimestamp(ts, 'delivery_deadline', { allowZero: false }));
      }

      const created = await proposeAmendment(currentDeal.id, {
        amount: decimalStr,
        amount_base_units: baseUnits,
        delivery_deadline: newDl,
      });
      await loadHistory(currentDeal.id);
      setActionSuccess(`Amendment v${created.agreement_version} proposed! Both parties must now sign consent.`);
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          (err as Error)?.message ??
          'Failed to propose amendment.'
      );
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  const handleSignAmendmentConsent = async (version: number) => {
    if (inFlightRef.current) return;
    if (!(await verifyWalletAndChain()) || !signer) return;
    inFlightRef.current = true;
    try {
      setLoadingAction(`signAmend-${version}`);
      setActionError(null);
      setActionSuccess(null);

      const signerBefore = getAddress(await signer.getAddress());
      const trustedDomain = resolveTrustedConsentDomain({
        contractVersion: currentDeal.contract_version,
        dealContractAddress: currentDeal.contract_address,
        requireDealContractAddress: true,
        chainId: dealChainId,
        currency: currentDeal.token_symbol,
        tokenAddress: currentDeal.token_address,
      });

      const challenge = await requestAmendmentChallenge(currentDeal.id, version);
      const amendmentRecord = history?.amendments.find((a) => a.agreement_version === version);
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
          expectedDealId: currentDeal.id,
          expectedOfferId: currentDeal.offer_id,
          expectedAgreementVersion: version,
          expectedAgreementHash: amendmentRecord?.agreement_hash,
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
          `Connected wallet changed (${formatAddress(signerNow)}) before signature prompt.`
        );
      }

      const signature = await signer.signTypedData(
        prepared.domain,
        { [prepared.primaryType]: prepared.types[prepared.primaryType] },
        prepared.message
      );

      const postSignAddr = getAddress(await signer.getAddress());
      if (postSignAddr.toLowerCase() !== signerBefore.toLowerCase()) {
        throw new Error('Connected wallet account changed during EIP-712 signing. Signature aborted.');
      }

      const verified = await verifyAmendmentConsent(currentDeal.id, version, {
        nonce: challenge.nonce,
        signature,
      });
      await loadHistory(currentDeal.id);
      setActionSuccess(
        `Amendment v${version} signed as ${verified.party_role}! ${
          verified.both_consented ? 'Both consented — ready to register on-chain.' : ''
        }`
      );
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          formatContractError(err)
      );
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  const handleRegisterInitialV1 = async () => {
    if (inFlightRef.current) return;
    if (!(await verifyWalletAndChain()) || !signer) return;
    inFlightRef.current = true;
    try {
      setLoadingAction('registerInitial');
      setActionError(null);
      setActionSuccess(null);
      const payload = await getContractFundingPayload(currentDeal.id);
      const res = await registerInitialAgreementV3({
        payload,
        signer,
        chainId: dealChainId,
        dealIdentity: {
          contract_version: currentDeal.contract_version,
          contract_address: currentDeal.contract_address,
          chain_id: dealChainId,
        },
      });
      setActionSuccess(`Initial v1 agreement anchored on-chain (Tx: ${res.txHash.slice(0, 12)}...).`);
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          formatContractError(err)
      );
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  const handleRegisterAmendmentOnChain = async (version: number) => {
    if (inFlightRef.current) return;
    if (!(await verifyWalletAndChain()) || !signer) return;
    inFlightRef.current = true;
    try {
      setLoadingAction(`regAmend-${version}`);
      setActionError(null);
      setActionSuccess(null);

      const payload = await getAmendmentRegistrationPayload(currentDeal.id, version);
      const regRes = await registerAgreementAmendmentV3({
        agreement: payload.agreement as unknown as CommercialAgreementV3Payload,
        buyerConsent: payload.buyerConsent,
        sellerConsent: payload.sellerConsent,
        contractAddress: payload.contract_address,
        chainId: payload.chain_id,
        signer,
        dealIdentity: {
          contract_version: currentDeal.contract_version,
          contract_address: currentDeal.contract_address,
          chain_id: dealChainId,
        },
      });
      await confirmAmendmentRegistration(currentDeal.id, version, regRes.txHash);
      const updated = await getEscrowDeal(currentDeal.id);
      setCurrentDeal(updated);
      onDealUpdated?.(updated);
      await loadHistory(currentDeal.id);
      setActionSuccess(
        `Amendment v${version} registered on-chain & confirmed (Tx: ${regRes.txHash.slice(0, 12)}...).`
      );
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          formatContractError(err)
      );
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  // ─── V3 Post-Funding Deadline Extension Handlers ───────────────────────────

  const parseExtensionTargetDeadline = (): number => {
    const rawTs = parseDatetimeLocalToUnixSeconds(extDeadlineInput, 'new_deadline');
    const currentDl = getExactDealDeadlineBigInt(currentDeal);
    if (currentDl !== null && BigInt(rawTs) <= currentDl) {
      throw new Error('New deadline must be strictly later than the current deal deadline.');
    }
    return rawTs;
  };

  const handleSignDeadlineExtension = async () => {
    if (inFlightRef.current) return;
    if (!(await verifyWalletAndChain()) || !signer) return;
    inFlightRef.current = true;
    try {
      setLoadingAction('signExt');
      setActionError(null);
      setActionSuccess(null);
      const signerBefore = getAddress(await signer.getAddress());
      const trustedDomain = resolveTrustedConsentDomain({
        contractVersion: currentDeal.contract_version,
        dealContractAddress: currentDeal.contract_address,
        requireDealContractAddress: true,
        chainId: dealChainId,
        currency: currentDeal.token_symbol,
        tokenAddress: currentDeal.token_address,
      });

      const newDeadline = parseExtensionTargetDeadline();
      const challenge = await requestDeadlineExtensionChallenge(currentDeal.id, newDeadline);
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
          expectedAgreementHash: currentDeal.agreement_hash ?? undefined,
          expectedChainDealId:
            currentDeal.chain_deal_id_exact ?? currentDeal.chain_deal_id ?? undefined,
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
          `Connected wallet changed (${formatAddress(signerNow)}) before signature prompt.`
        );
      }

      const signature = await signer.signTypedData(
        prepared.domain,
        { [prepared.primaryType]: prepared.types[prepared.primaryType] },
        prepared.message
      );

      const postSignAddr = getAddress(await signer.getAddress());
      if (postSignAddr.toLowerCase() !== signerBefore.toLowerCase()) {
        throw new Error('Connected wallet account changed during EIP-712 signing. Signature aborted.');
      }

      const verified = await verifyDeadlineExtensionConsent(currentDeal.id, {
        nonce: challenge.nonce,
        signature,
      });
      setActionSuccess(
        `Deadline extension consent signed as ${verified.party_role}! ${
          verified.both_consented ? 'Both consented — execute on-chain now.' : 'Waiting for counterparty.'
        }`
      );
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          formatContractError(err)
      );
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  const handleExecuteDeadlineExtension = async () => {
    if (inFlightRef.current) return;
    if (!(await verifyWalletAndChain()) || !signer) return;
    inFlightRef.current = true;
    try {
      setLoadingAction('execExt');
      setActionError(null);
      setActionSuccess(null);
      const newDeadline = parseExtensionTargetDeadline();
      const payload = await getDeadlineExtensionPayload(currentDeal.id, newDeadline);
      const extRes = await extendDeliveryDeadlineV3({
        chainDealId: payload.chain_deal_id,
        newDeadline: payload.new_deadline,
        buyerProof: payload.buyerProof,
        sellerProof: payload.sellerProof,
        contractAddress: payload.contract_address,
        chainId: payload.chain_id,
        signer,
        dealIdentity: {
          contract_version: currentDeal.contract_version,
          contract_address: currentDeal.contract_address,
          chain_id: dealChainId,
        },
      });
      await confirmDeadlineExtension(currentDeal.id, newDeadline, extRes.txHash);
      const updated = await getEscrowDeal(currentDeal.id);
      setCurrentDeal(updated);
      onDealUpdated?.(updated);
      await loadHistory(currentDeal.id);
      setActionSuccess(
        `Delivery deadline extended on-chain & confirmed (Tx: ${extRes.txHash.slice(0, 12)}...).`
      );
    } catch (err: unknown) {
      setActionError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          formatContractError(err)
      );
    } finally {
      setLoadingAction(null);
      inFlightRef.current = false;
    }
  };

  return (
    <Modal open={open} onClose={onClose} size="lg">
      <div className="space-y-5">
        {/* Header */}
        <div className="flex items-start justify-between gap-4 pb-4 border-b border-slate-800">
          <div>
            <div className="flex items-center gap-2">
              <Shield className="w-5 h-5 text-cyan-400" />
              <h2 className="text-lg font-bold text-white">Escrow Transaction Details</h2>
              {display.contractVersion && (
                <Badge variant="info">{display.contractVersion.toUpperCase()}</Badge>
              )}
            </div>
            <p className="text-xs text-slate-400 mt-1 font-mono">Deal UUID: {currentDeal.id}</p>
          </div>
          <div className="flex items-center gap-2">
            {getStatusBadge(currentDeal.on_chain_state)}
            <Button
              variant="ghost"
              size="sm"
              onClick={handleSync}
              disabled={syncing}
              title="Sync state from blockchain"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${syncing ? 'animate-spin' : ''}`} />
            </Button>
          </div>
        </div>

        {/* View Tabs when V3 */}
        {isV3 && (
          <div className="flex items-center gap-2 border-b border-slate-800 pb-2 text-xs">
            <button
              type="button"
              onClick={() => setActiveTab('overview')}
              className={`px-3 py-1.5 rounded-lg font-medium ${
                activeTab === 'overview' ? 'bg-blue-600 text-white' : 'text-slate-400 hover:text-white'
              }`}
            >
              Deal Details & Actions
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('lifecycle')}
              className={`px-3 py-1.5 rounded-lg font-medium flex items-center gap-1.5 ${
                activeTab === 'lifecycle' ? 'bg-blue-600 text-white' : 'text-slate-400 hover:text-white'
              }`}
            >
              <History className="w-3.5 h-3.5" />
              Amendments, Extensions & History
            </button>
          </div>
        )}

        {actionError && (
          <div className="p-3 rounded-lg bg-red-950/40 border border-red-500/20 text-red-300 text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span className="flex-1">{actionError}</span>
          </div>
        )}
        {actionSuccess && (
          <div className="p-3 rounded-lg bg-green-950/40 border border-green-500/20 text-green-300 text-xs flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span className="flex-1">{actionSuccess}</span>
          </div>
        )}

        {activeTab === 'overview' ? (
          <>
            {/* Commercial & Token Terms */}
            <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800 space-y-3">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <FileText className="w-4 h-4 text-cyan-400" />
                  <span className="text-sm font-semibold text-white">
                    {currentDeal.requirement_title || 'Marketplace Escrow'}
                  </span>
                </div>
                {currentDeal.requirement_category && (
                  <span className="text-xs px-2 py-0.5 rounded bg-slate-800 text-slate-300 flex items-center gap-1">
                    <Tag className="w-3 h-3" />
                    {currentDeal.requirement_category}
                  </span>
                )}
              </div>

              {currentDeal.offer_terms && (
                <div className="text-xs text-slate-300 bg-slate-950/40 p-2.5 rounded border border-slate-800/80">
                  <span className="text-slate-400 block mb-1 font-medium">Agreed Offer Terms:</span>
                  <p className="whitespace-pre-wrap">{currentDeal.offer_terms}</p>
                </div>
              )}

              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 pt-2 text-xs">
                <div>
                  <span className="text-slate-400 block">Escrow Amount</span>
                  <span className="text-white font-bold text-sm">{display.formattedAmount}</span>
                  {display.amountBaseUnits && (
                    <span className="text-[10px] font-mono text-slate-400 block truncate">
                      {display.amountBaseUnits} base ({display.tokenDecimals ?? '?'} dec)
                    </span>
                  )}
                </div>
                <div>
                  <span className="text-slate-400 block">On-Chain ID</span>
                  <span className="font-mono text-cyan-400 font-semibold">
                    {currentDeal.chain_deal_id !== null ? `#${currentDeal.chain_deal_id}` : 'Not Funded'}
                  </span>
                </div>
                <div>
                  <span className="text-slate-400 block">Created</span>
                  <span className="text-slate-200">{createdDate.toLocaleDateString()}</span>
                </div>
                <div>
                  <span className="text-slate-400 block">Delivery Deadline</span>
                  <div className="flex items-center gap-1">
                    <Clock className="w-3 h-3 text-slate-400" />
                    <span className={isDeadlinePassed ? 'text-amber-400 font-medium' : 'text-slate-200'}>
                      {deadlineDisplayStr}
                    </span>
                  </div>
                </div>
              </div>

              {/* V3 Multi-Token, Fee, Chain & Agreement Version Grid */}
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 pt-3 border-t border-slate-800 text-xs">
                <div>
                  <span className="text-slate-400 block">Network</span>
                  <span className="text-slate-200">
                    {display.chainId ? getNetworkDisplayName(display.chainId) : 'Unavailable'}
                  </span>
                </div>
                <div>
                  <span className="text-slate-400 block">Token Address</span>
                  <span className="font-mono text-slate-200">
                    {display.tokenAddress ? formatAddress(display.tokenAddress) : 'Unavailable'}
                  </span>
                </div>
                <div>
                  <span className="text-slate-400 block">Protocol Fee</span>
                  <span className="text-slate-200">
                    {display.feeBps !== null
                      ? `${display.formattedFeePercent} (${display.feeBps} bps)`
                      : 'N/A'}
                  </span>
                  {display.formattedNetSellerAmount && (
                    <span className="text-[10px] text-emerald-400 block">
                      Seller net: {display.formattedNetSellerAmount}
                    </span>
                  )}
                </div>
                <div>
                  <span className="text-slate-400 block">Agreement Version</span>
                  <span className="font-mono text-cyan-300">
                    {display.agreementVersion !== null ? `v${display.agreementVersion}` : 'N/A'}
                  </span>
                </div>
              </div>
            </div>

            {/* Counterparty Wallets */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
              <div className="p-3 rounded-lg bg-slate-900/40 border border-slate-800 space-y-1.5">
                <div className="flex items-center gap-1.5 text-slate-400">
                  <User className="w-3.5 h-3.5 text-blue-400" />
                  <span className="font-medium text-slate-300">Buyer</span>
                  {viewerRole === 'buyer' && (
                    <span className="text-[10px] px-1.5 rounded bg-blue-500/10 text-blue-400 border border-blue-500/20 ml-auto">
                      You
                    </span>
                  )}
                </div>
                <p className="font-semibold text-white">{currentDeal.buyer_display_name || 'Buyer'}</p>
                {currentDeal.buyer_wallet_address ? (
                  <div className="flex items-center justify-between font-mono text-[11px] text-slate-300 bg-slate-950/60 p-1.5 rounded">
                    <span>{formatAddress(currentDeal.buyer_wallet_address)}</span>
                    <button
                      type="button"
                      onClick={() => copyToClipboard(currentDeal.buyer_wallet_address!, 'buyer_addr')}
                      className="text-slate-400 hover:text-white"
                    >
                      {copiedKey === 'buyer_addr' ? <CheckCircle2 className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                    </button>
                  </div>
                ) : (
                  <p className="text-slate-400 italic">No wallet registered</p>
                )}
              </div>

              <div className="p-3 rounded-lg bg-slate-900/40 border border-slate-800 space-y-1.5">
                <div className="flex items-center gap-1.5 text-slate-400">
                  <User className="w-3.5 h-3.5 text-emerald-400" />
                  <span className="font-medium text-slate-300">Seller</span>
                  {viewerRole === 'seller' && (
                    <span className="text-[10px] px-1.5 rounded bg-emerald-500/10 text-emerald-400 border border-emerald-500/20 ml-auto">
                      You
                    </span>
                  )}
                </div>
                <p className="font-semibold text-white">{currentDeal.seller_display_name || 'Seller'}</p>
                {currentDeal.seller_wallet_address ? (
                  <div className="flex items-center justify-between font-mono text-[11px] text-slate-300 bg-slate-950/60 p-1.5 rounded">
                    <span>{formatAddress(currentDeal.seller_wallet_address)}</span>
                    <button
                      type="button"
                      onClick={() => copyToClipboard(currentDeal.seller_wallet_address!, 'seller_addr')}
                      className="text-slate-400 hover:text-white"
                    >
                      {copiedKey === 'seller_addr' ? <CheckCircle2 className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                    </button>
                  </div>
                ) : (
                  <p className="text-slate-400 italic">No wallet registered</p>
                )}
              </div>
            </div>

            {/* Cryptographic & Contract Proofs */}
            <div className="p-3 rounded-lg bg-slate-950/60 border border-slate-800 space-y-2 text-xs">
              <div className="flex items-center gap-1.5 text-slate-300 font-medium">
                <Hash className="w-3.5 h-3.5 text-cyan-400" />
                <span>On-Chain Cryptographic & V3 Metadata</span>
              </div>

              <div className="space-y-1 font-mono text-[11px]">
                {currentDeal.fund_tx_hash && (
                  <div className="flex items-center justify-between text-slate-400 bg-slate-900/50 p-1.5 rounded gap-2">
                    <span>Funding Tx:</span>
                    <span className="text-slate-200 truncate">{currentDeal.fund_tx_hash}</span>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {explorerUrl && (
                        <a href={explorerUrl} target="_blank" rel="noopener noreferrer" className="text-cyan-400 hover:underline">
                          <ExternalLink className="w-3 h-3" />
                        </a>
                      )}
                      <button
                        type="button"
                        onClick={() => copyToClipboard(currentDeal.fund_tx_hash!, 'tx_hash')}
                        className="text-slate-400 hover:text-white"
                      >
                        {copiedKey === 'tx_hash' ? <CheckCircle2 className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                      </button>
                    </div>
                  </div>
                )}
                {currentDeal.agreement_hash && (
                  <div className="flex items-center justify-between text-slate-400 bg-slate-900/50 p-1.5 rounded">
                    <span>Agreement Hash:</span>
                    <span className="text-slate-200 truncate mx-2">{currentDeal.agreement_hash}</span>
                    <button
                      type="button"
                      onClick={() => copyToClipboard(currentDeal.agreement_hash!, 'ag_hash')}
                      className="text-slate-400 hover:text-white shrink-0"
                    >
                      {copiedKey === 'ag_hash' ? <CheckCircle2 className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                    </button>
                  </div>
                )}
                {display.previousAgreementHash && (
                  <div className="flex items-center justify-between text-slate-400 bg-slate-900/50 p-1.5 rounded">
                    <span>Previous Hash:</span>
                    <span className="text-slate-200 truncate mx-2">{display.previousAgreementHash}</span>
                  </div>
                )}
                {display.treasuryAddress && (
                  <div className="flex items-center justify-between text-slate-400 bg-slate-900/50 p-1.5 rounded">
                    <span>Treasury Address:</span>
                    <span className="text-slate-200 truncate mx-2">{formatAddress(display.treasuryAddress)}</span>
                  </div>
                )}
                {currentDeal.contract_address && (
                  <div className="flex items-center justify-between text-slate-400 bg-slate-900/50 p-1.5 rounded">
                    <span>Contract Address ({(currentDeal.contract_version || 'unknown').toUpperCase()}):</span>
                    <span className="text-slate-200 truncate mx-2">{formatAddress(currentDeal.contract_address)}</span>
                    <button
                      type="button"
                      onClick={() => copyToClipboard(currentDeal.contract_address!, 'contract_addr')}
                      className="text-slate-400 hover:text-white shrink-0"
                    >
                      {copiedKey === 'contract_addr' ? <CheckCircle2 className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                    </button>
                  </div>
                )}
              </div>
            </div>

            {/* Authorized On-Chain Actions */}
            <div className="pt-2 border-t border-slate-800 space-y-3">
              <span className="text-xs font-semibold text-slate-300 block">Authorized Actions</span>

              {currentDeal.chain_deal_id === null ? (
                <p className="text-xs text-slate-400 italic">
                  Deal is in pre-funding state (not yet funded on-chain).
                </p>
              ) : (
                <div className="flex flex-wrap items-center gap-2">
                  {viewerRole === 'buyer' && (
                    <>
                      {currentDeal.on_chain_state === 'FUNDED' && (
                        <>
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={!!loadingAction}
                            onClick={() =>
                              executeContractAction(
                                'confirmDelivery',
                                confirmDeliveryOnChain,
                                'Delivery confirmed! Seller can now withdraw payment.'
                              )
                            }
                          >
                            {loadingAction === 'confirmDelivery' ? <Spinner size="sm" /> : 'Confirm Delivery'}
                          </Button>

                          {isDeadlinePassed ? (
                            <Button
                              size="sm"
                              variant="secondary"
                              disabled={!!loadingAction}
                              onClick={() =>
                                executeContractAction(
                                  'cancelExpired',
                                  cancelExpiredOnChain,
                                  'Deal cancelled and funds refunded to your wallet.'
                                )
                              }
                            >
                              {loadingAction === 'cancelExpired' ? <Spinner size="sm" /> : 'Cancel & Refund (Expired)'}
                            </Button>
                          ) : (
                            <span className="text-[11px] text-slate-400 italic">
                              (Cancellation unlocks after {deadlineDisplayStr})
                            </span>
                          )}

                          <Button
                            size="sm"
                            variant="danger"
                            disabled={!!loadingAction}
                            onClick={() =>
                              executeContractAction(
                                'raiseDispute',
                                raiseDisputeOnChain,
                                'Dispute raised. Funds are locked pending arbitration.'
                              )
                            }
                          >
                            {loadingAction === 'raiseDispute' ? <Spinner size="sm" /> : 'Raise Dispute'}
                          </Button>
                        </>
                      )}

                      {currentDeal.on_chain_state === 'CONFIRMED' && (
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={!!loadingAction}
                          onClick={() =>
                            executeContractAction(
                              'raiseDispute',
                              raiseDisputeOnChain,
                              'Dispute raised. Funds are locked pending arbitration.'
                            )
                          }
                        >
                          {loadingAction === 'raiseDispute' ? <Spinner size="sm" /> : 'Raise Dispute'}
                        </Button>
                      )}
                    </>
                  )}

                  {viewerRole === 'seller' && (
                    <>
                      {currentDeal.on_chain_state === 'CONFIRMED' && (
                        <>
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={!!loadingAction}
                            onClick={() =>
                              executeContractAction(
                                'withdrawPayment',
                                withdrawPaymentOnChain,
                                'Payment released and transferred to your wallet!'
                              )
                            }
                          >
                            {loadingAction === 'withdrawPayment' ? <Spinner size="sm" /> : 'Withdraw Payment'}
                          </Button>
                          <Button
                            size="sm"
                            variant="danger"
                            disabled={!!loadingAction}
                            onClick={() =>
                              executeContractAction(
                                'raiseDispute',
                                raiseDisputeOnChain,
                                'Dispute raised. Funds are locked pending arbitration.'
                              )
                            }
                          >
                            {loadingAction === 'raiseDispute' ? <Spinner size="sm" /> : 'Raise Dispute'}
                          </Button>
                        </>
                      )}

                      {currentDeal.on_chain_state === 'FUNDED' && (
                        <>
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={!!loadingAction}
                            onClick={() =>
                              executeContractAction(
                                'refundBuyer',
                                refundBuyerOnChain,
                                'Refund issued to buyer.'
                              )
                            }
                          >
                            {loadingAction === 'refundBuyer' ? <Spinner size="sm" /> : 'Voluntary Refund to Buyer'}
                          </Button>
                          <Button
                            size="sm"
                            variant="danger"
                            disabled={!!loadingAction}
                            onClick={() =>
                              executeContractAction(
                                'raiseDispute',
                                raiseDisputeOnChain,
                                'Dispute raised. Funds are locked pending arbitration.'
                              )
                            }
                          >
                            {loadingAction === 'raiseDispute' ? <Spinner size="sm" /> : 'Raise Dispute'}
                          </Button>
                        </>
                      )}
                    </>
                  )}

                  {['RELEASED', 'REFUNDED', 'CANCELLED', 'RESOLVED'].includes(
                    currentDeal.on_chain_state || ''
                  ) && (
                    <p className="text-xs text-slate-400 italic">
                      Deal reached terminal state ({currentDeal.on_chain_state}).
                    </p>
                  )}
                  {currentDeal.on_chain_state === 'DISPUTED' && (
                    <p className="text-xs text-amber-400 flex items-center gap-1.5">
                      <AlertTriangle className="w-3.5 h-3.5" />
                      Deal is under dispute pending arbitrator resolution.
                    </p>
                  )}
                </div>
              )}
            </div>
          </>
        ) : (
          /* V3 Lifecycle Tab: Amendments, Deadline Extensions & Audit Timeline */
          <div className="space-y-4 text-xs">
            {/* Pre-Funding Amendment Controls */}
            {currentDeal.on_chain_state === null && currentDeal.chain_deal_id === null && (
              <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800 space-y-3">
                <div className="flex items-center justify-between">
                  <h3 className="font-semibold text-white">Pre-Funding Agreement Amendment</h3>
                  {viewerRole === 'buyer' && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={!!loadingAction}
                      onClick={handleRegisterInitialV1}
                    >
                      {loadingAction === 'registerInitial' ? <Spinner size="sm" /> : 'Anchor Initial v1 On-Chain'}
                    </Button>
                  )}
                </div>
                <p className="text-slate-400">
                  Propose revised amount ({display.tokenSymbol}) or delivery deadline before funding. Token & treasury remain immutable.
                </p>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <Input
                    label={`New Amount (${display.tokenSymbol})`}
                    placeholder="Optional"
                    value={amendAmountInput}
                    onChange={(e) => setAmendAmountInput(e.target.value)}
                  />
                  <Input
                    label="New Delivery Deadline"
                    type="datetime-local"
                    value={amendDeadlineInput}
                    onChange={(e) => setAmendDeadlineInput(e.target.value)}
                  />
                </div>
                <Button
                  size="sm"
                  onClick={handleProposeAmendment}
                  disabled={!!loadingAction || (!amendAmountInput.trim() && !amendDeadlineInput)}
                >
                  {loadingAction === 'proposeAmendment' ? <Spinner size="sm" /> : 'Propose Next Amendment'}
                </Button>
              </div>
            )}

            {/* Post-Funding Deadline Extension Controls */}
            {currentDeal.on_chain_state === 'FUNDED' && (
              <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800 space-y-3">
                <h3 className="font-semibold text-white">Post-Funding Deadline Extension</h3>
                <p className="text-slate-400">
                  Mutually extend the delivery deadline via bilateral EIP-712 DeadlineExtension signatures without altering the locked agreement hash.
                </p>
                <Input
                  label="Target New Deadline (must be > current deadline)"
                  type="datetime-local"
                  value={extDeadlineInput}
                  onChange={(e) => setExtDeadlineInput(e.target.value)}
                />
                <div className="flex flex-wrap gap-2">
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={!!loadingAction}
                    onClick={handleSignDeadlineExtension}
                  >
                    {loadingAction === 'signExt' ? <Spinner size="sm" /> : 'Sign Extension Consent (EIP-712)'}
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    disabled={!!loadingAction}
                    onClick={handleExecuteDeadlineExtension}
                  >
                    {loadingAction === 'execExt' ? <Spinner size="sm" /> : 'Execute & Confirm Extension'}
                  </Button>
                </div>
              </div>
            )}

            {/* Audit History */}
            <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="font-semibold text-white">Immutable Lifecycle History</h3>
                <Button size="sm" variant="ghost" onClick={() => loadHistory(currentDeal.id)}>
                  Refresh
                </Button>
              </div>

              {loadingHistory ? (
                <div className="flex justify-center py-4">
                  <Spinner size="sm" />
                </div>
              ) : !history ? (
                <p className="text-slate-400 italic">No lifecycle history loaded yet.</p>
              ) : (
                <div className="space-y-3">
                  <div className="text-slate-300 font-mono text-[11px]">
                    Active Version: v{history.current_version} • Deadline:{' '}
                    {formatUnixTimestampDisplay(history.current_deadline, 'locale')}
                  </div>

                  {history.amendments.length === 0 ? (
                    <p className="text-slate-400">No pre-funding amendments proposed.</p>
                  ) : (
                    <div className="space-y-2">
                      {history.amendments.map((am) => (
                        <div
                          key={am.id}
                          className="p-2.5 rounded-lg bg-slate-950/60 border border-slate-800 flex flex-wrap items-center justify-between gap-2"
                        >
                          <div>
                            <p className="font-semibold text-white">
                              v{am.agreement_version} ({am.status}) —{' '}
                              {formatTokenUnitsExact(am.amount_base_units, am.token_decimals)} {am.token_symbol}
                            </p>
                            <p className="text-[11px] text-slate-400">
                              Deadline: {formatUnixTimestampDisplay(am.delivery_deadline, 'locale')}
                            </p>
                          </div>
                          {am.status !== 'REGISTERED' && am.status !== 'SUPERSEDED' && (
                            <div className="flex gap-1.5">
                              <Button
                                size="sm"
                                variant="secondary"
                                disabled={!!loadingAction}
                                onClick={() => handleSignAmendmentConsent(am.agreement_version)}
                              >
                                Sign Consent
                              </Button>
                              {am.status === 'CONSENTED' && (
                                <Button
                                  size="sm"
                                  variant="primary"
                                  disabled={!!loadingAction}
                                  onClick={() => handleRegisterAmendmentOnChain(am.agreement_version)}
                                >
                                  Register On-Chain
                                </Button>
                              )}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  {history.deadline_extensions.length > 0 && (
                    <div className="space-y-1.5 pt-2 border-t border-slate-800">
                      <p className="font-semibold text-slate-300">Executed Deadline Extensions</p>
                      {history.deadline_extensions.map((ext) => (
                        <div key={ext.id} className="p-2 rounded bg-slate-950/60 border border-slate-800 text-[11px]">
                          {formatUnixTimestampDisplay(ext.old_deadline, 'locale')} →{' '}
                          <span className="text-cyan-300 font-semibold">
                            {formatUnixTimestampDisplay(ext.new_deadline, 'locale')}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        )}

        <div className="pt-3 border-t border-slate-800 flex justify-end">
          <Button variant="ghost" size="sm" onClick={onClose}>
            Close
          </Button>
        </div>
      </div>
    </Modal>
  );
}
