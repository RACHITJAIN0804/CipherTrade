import { useEffect, useState, useCallback } from 'react';
import { getAddress } from 'ethers';
import {
  AlertCircle,
  CheckCircle2,
  Coins,
  FileSignature,
  RefreshCw,
  ShieldCheck,
  Wallet,
} from 'lucide-react';
import { listMyOffers, withdrawOffer } from '../../services/offerService';
import {
  getConsentStatus,
  getEscrowDeal,
  getEscrowDealByOffer,
  listEscrowTokens,
  requestConsentChallenge,
  resolveTrustedConsentDomain,
  validateAndPrepareConsentChallenge,
  verifyConsentSignature,
  type ConsentStatusResponse,
} from '../../services/escrowService';
import { formatTokenUnitsExact } from '../../utils/numeric';
import { getNetworkDisplayName } from '../../utils/wallet';
import { useWallet } from '../../context/WalletContext';
import { OfferCard } from '../../components/OfferCard';
import { Button } from '../../components/ui/Button';
import { Modal } from '../../components/ui/Modal';
import { Spinner } from '../../components/ui/Spinner';
import { EmptyState } from '../../components/ui/EmptyState';
import type { EscrowDeal, Offer } from '../../types';

export function SellerOffers() {
  const {
    account,
    chainId,
    defaultChainId,
    isConnected,
    provider,
    signer,
    connectWallet,
    switchToChain,
    isWalletVerified,
    verifyWalletOwnership,
    formatAddress,
  } = useWallet();

  const [offers, setOffers] = useState<Offer[]>([]);
  const [loading, setLoading] = useState(true);
  const [statusFilter, setStatusFilter] = useState<string>('all');
  const [error, setError] = useState<string | null>(null);
  const [actionLoadingId, setActionLoadingId] = useState<string | null>(null);

  // Seller Consent Modal state
  const [consentOffer, setConsentOffer] = useState<Offer | null>(null);
  const [consentDeal, setConsentDeal] = useState<EscrowDeal | null>(null);
  const [consentStatus, setConsentStatus] = useState<ConsentStatusResponse | null>(null);
  const [loadingConsent, setLoadingConsent] = useState(false);
  const [signingConsent, setSigningConsent] = useState(false);
  const [consentError, setConsentError] = useState<string | null>(null);
  const [consentSuccess, setConsentSuccess] = useState<string | null>(null);

  const fetchOffers = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const params = statusFilter !== 'all' ? { offer_status: statusFilter } : undefined;
      const res = await listMyOffers(params);
      setOffers(res.items || []);
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to load your offers.'
      );
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => {
    fetchOffers();
  }, [fetchOffers]);

  const handleWithdraw = async (offerId: string) => {
    try {
      setActionLoadingId(offerId);
      setError(null);
      const updated = await withdrawOffer(offerId);
      setOffers((prev) => prev.map((o) => (o.id === offerId ? updated : o)));
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to withdraw offer.'
      );
    } finally {
      setActionLoadingId(null);
    }
  };

  const openConsentModal = async (offer: Offer) => {
    setConsentOffer(offer);
    setConsentDeal(null);
    setConsentStatus(null);
    setConsentError(null);
    setConsentSuccess(null);
    setLoadingConsent(true);
    try {
      const status = await getConsentStatus(offer.id, true);
      setConsentStatus(status);
      if (status.deal_id) {
        const deal = await getEscrowDeal(status.deal_id).catch(() => null);
        setConsentDeal(deal);
      }
    } catch (err: unknown) {
      setConsentError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Could not retrieve consent status for this accepted offer.'
      );
    } finally {
      setLoadingConsent(false);
    }
  };

  const handleSellerSignConsent = async () => {
    if (!consentOffer) return;
    if (!isConnected || !signer || !account) {
      await connectWallet();
      return;
    }

    const requiredChain = consentOffer.chain_id ?? consentDeal?.chain_id ?? undefined;
    if (requiredChain && chainId !== requiredChain) {
      await switchToChain(requiredChain);
      return;
    }

    if (!isWalletVerified) {
      const ok = await verifyWalletOwnership(requiredChain);
      if (!ok) return;
    }

    setSigningConsent(true);
    setConsentError(null);
    setConsentSuccess(null);

    try {
      const signerBefore = getAddress(await signer.getAddress());
      const challenge = await requestConsentChallenge(consentOffer.id, true);

      // Independently fetch persisted draft deal & token registry metadata (never trust challenge.domain)
      let persistedDeal = consentDeal;
      if (!persistedDeal) {
        persistedDeal = await getEscrowDealByOffer(consentOffer.id).catch(() => null);
        if (persistedDeal) {
          setConsentDeal(persistedDeal);
        }
      }

      const targetChain =
        persistedDeal?.chain_id ?? consentOffer.chain_id ?? defaultChainId;
      if (chainId !== targetChain) {
        throw new Error(
          `Connected network (${getNetworkDisplayName(chainId)}) does not match agreement network (${getNetworkDisplayName(targetChain)}). Switch networks and retry.`
        );
      }

      const tokenList = await listEscrowTokens(targetChain).catch(() => null);
      const trustedDomain = resolveTrustedConsentDomain({
        contractVersion: persistedDeal?.contract_version,
        dealContractAddress: persistedDeal?.contract_address,
        requireDealContractAddress: Boolean(persistedDeal),
        chainId: targetChain,
        currency: consentOffer.currency || persistedDeal?.token_symbol || 'ETH',
        tokenAddress: consentOffer.token_address || persistedDeal?.token_address,
        tokenRegistryV3Address: tokenList?.v3_contract_address ?? null,
        hasTokenRegistryResponse: Boolean(tokenList),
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
          expectedOfferId: consentOffer.id,
          expectedDealId: persistedDeal?.id ?? consentStatus?.deal_id ?? undefined,
          expectedAgreementHash:
            persistedDeal?.agreement_hash ?? consentStatus?.agreement_hash ?? undefined,
          rejectExpired: true,
        }
      );

      // Revalidate active provider chain and wallet account immediately before MetaMask signature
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
          `Active wallet changed (${formatAddress(signerNow)}) after challenge retrieval. Retry signing.`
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

      const verified = await verifyConsentSignature(
        consentOffer.id,
        { nonce: challenge.nonce, signature },
        true
      );
      setConsentSuccess(
        `Seller EIP-712 consent recorded! ${
          verified.both_consented ? 'Both parties have signed — buyer can now fund.' : 'Waiting for buyer signature.'
        }`
      );
      const refreshed = await getConsentStatus(consentOffer.id, true);
      setConsentStatus(refreshed);
    } catch (err: unknown) {
      setConsentError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          (err as Error)?.message ??
          'Failed to sign seller agreement consent.'
      );
    } finally {
      setSigningConsent(false);
    }
  };

  const tabs = [
    { label: 'All Offers', value: 'all' },
    { label: 'Pending', value: 'pending' },
    { label: 'Accepted', value: 'accepted' },
    { label: 'Rejected', value: 'rejected' },
    { label: 'Withdrawn', value: 'withdrawn' },
  ];

  const offerSymbol = consentOffer?.currency || 'ETH';
  const offerDecimals = consentOffer?.token_decimals ?? (offerSymbol === 'ETH' ? 18 : 6);
  const offerFormattedAmount =
    consentOffer?.price_base_units != null
      ? `${formatTokenUnitsExact(consentOffer.price_base_units, offerDecimals)} ${offerSymbol}`
      : consentOffer
        ? `${consentOffer.price_eth} ${offerSymbol}`
        : '';

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white tracking-tight">My Submitted Offers</h1>
          <p className="text-slate-400 text-sm mt-1">
            Track seller proposals and sign EIP-712 agreement consent for accepted V2/V3 deals.
          </p>
        </div>
        <Button
          variant="secondary"
          size="sm"
          onClick={fetchOffers}
          leftIcon={<RefreshCw className="w-4 h-4" />}
        >
          Refresh
        </Button>
      </div>

      <div className="flex items-center gap-1 border-b border-slate-800 pb-2 overflow-x-auto">
        {tabs.map((tab) => (
          <button
            key={tab.value}
            onClick={() => setStatusFilter(tab.value)}
            className={`px-3 py-1.5 text-sm font-medium rounded-lg transition-colors whitespace-nowrap ${
              statusFilter === tab.value
                ? 'bg-blue-600 text-white'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {error && (
        <div className="p-4 rounded-lg bg-red-950/40 border border-red-500/20 text-red-300 text-sm flex items-center gap-2">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {loading ? (
        <div className="flex justify-center py-16">
          <Spinner size="lg" />
        </div>
      ) : offers.length === 0 ? (
        <EmptyState
          icon={<Coins className="w-10 h-10 text-slate-500" />}
          title="No offers found"
          description={
            statusFilter === 'all'
              ? 'You have not submitted any offers yet. Browse the marketplace to submit proposals.'
              : `No offers with status "${statusFilter}".`
          }
        />
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {offers.map((offer) => (
            <OfferCard
              key={offer.id}
              offer={offer}
              viewerRole="seller"
              onWithdraw={handleWithdraw}
              onSignConsent={openConsentModal}
              loading={actionLoadingId === offer.id}
            />
          ))}
        </div>
      )}

      {/* Seller Consent Signing Modal */}
      <Modal
        open={Boolean(consentOffer)}
        onClose={() => setConsentOffer(null)}
        title="Seller Cryptographic Consent (EIP-712)"
        size="md"
      >
        {consentOffer && (
          <div className="space-y-4 text-sm text-slate-200">
            <div className="p-3.5 rounded-lg bg-slate-900/70 border border-slate-800 space-y-1.5 text-xs">
              <div className="flex justify-between">
                <span className="text-slate-400">Offer Amount:</span>
                <span className="font-semibold text-white">{offerFormattedAmount}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">Network Chain ID:</span>
                <span className="font-mono text-cyan-400">
                  {consentOffer.chain_id ? getNetworkDisplayName(consentOffer.chain_id) : 'Backend Default'}
                </span>
              </div>
              {consentStatus?.deal_id && (
                <div className="flex justify-between">
                  <span className="text-slate-400">Persisted Deal UUID:</span>
                  <span className="font-mono text-slate-300 truncate max-w-[200px]">
                    {consentStatus.deal_id}
                  </span>
                </div>
              )}
              {consentStatus?.agreement_hash && (
                <div className="pt-1 border-t border-slate-800">
                  <span className="text-slate-400 block mb-0.5">Canonical Agreement Hash:</span>
                  <span className="font-mono text-[11px] text-emerald-300 break-all">
                    {consentStatus.agreement_hash}
                  </span>
                </div>
              )}
            </div>

            {loadingConsent ? (
              <div className="flex justify-center py-6">
                <Spinner size="md" />
              </div>
            ) : consentStatus ? (
              <div className="grid grid-cols-2 gap-3 text-xs">
                <div className="p-2.5 rounded-lg bg-slate-900/50 border border-slate-800">
                  <p className="font-semibold text-slate-200">Buyer Consent</p>
                  <p className={consentStatus.buyer_consented ? 'text-emerald-400 mt-1' : 'text-amber-400 mt-1'}>
                    {consentStatus.buyer_consented ? 'Signed' : 'Pending'}
                  </p>
                </div>
                <div className="p-2.5 rounded-lg bg-slate-900/50 border border-slate-800">
                  <p className="font-semibold text-slate-200">Seller Consent (You)</p>
                  <p className={consentStatus.seller_consented ? 'text-emerald-400 mt-1' : 'text-amber-400 mt-1'}>
                    {consentStatus.seller_consented ? 'Signed' : 'Pending'}
                  </p>
                </div>
              </div>
            ) : null}

            {!isConnected && (
              <div className="p-3 rounded-lg bg-blue-950/30 border border-blue-500/30 text-xs flex items-center justify-between gap-2">
                <span>Connect your verified seller MetaMask wallet to sign.</span>
                <Button size="sm" onClick={connectWallet} leftIcon={<Wallet className="w-3.5 h-3.5" />}>
                  Connect
                </Button>
              </div>
            )}

            {isConnected && consentOffer.chain_id && chainId !== consentOffer.chain_id && (
              <div className="p-3 rounded-lg bg-amber-950/30 border border-amber-500/30 text-xs flex items-center justify-between gap-2 text-amber-200">
                <span>
                  Switch wallet to {getNetworkDisplayName(consentOffer.chain_id)} before signing.
                </span>
                <Button size="sm" variant="secondary" onClick={() => switchToChain(consentOffer.chain_id!)}>
                  Switch Network
                </Button>
              </div>
            )}

            {consentError && (
              <div className="p-3 rounded-lg bg-red-950/40 border border-red-500/20 text-red-300 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{consentError}</span>
              </div>
            )}

            {consentSuccess && (
              <div className="p-3 rounded-lg bg-emerald-950/40 border border-emerald-500/20 text-emerald-300 text-xs flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 shrink-0" />
                <span>{consentSuccess}</span>
              </div>
            )}

            <div className="flex justify-end gap-2 pt-2">
              <Button variant="secondary" size="sm" onClick={() => setConsentOffer(null)}>
                Close
              </Button>
              {!consentStatus?.seller_consented && (
                <Button
                  size="sm"
                  onClick={handleSellerSignConsent}
                  loading={signingConsent}
                  disabled={loadingConsent}
                  leftIcon={
                    consentOffer.chain_id && chainId !== consentOffer.chain_id ? (
                      <ShieldCheck className="w-4 h-4" />
                    ) : (
                      <FileSignature className="w-4 h-4" />
                    )
                  }
                >
                  {!isConnected
                    ? 'Connect Wallet'
                    : consentOffer.chain_id && chainId !== consentOffer.chain_id
                      ? `Switch to ${getNetworkDisplayName(consentOffer.chain_id)}`
                      : !isWalletVerified
                        ? 'Verify Wallet (SIWE)'
                        : 'Sign Agreement Consent (EIP-712)'}
                </Button>
              )}
            </div>
          </div>
        )}
      </Modal>
    </div>
  );
}
