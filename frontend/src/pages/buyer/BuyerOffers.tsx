import { useEffect, useState, useCallback } from 'react';
import { ShieldCheck, RefreshCw, AlertCircle, Coins } from 'lucide-react';
import { listMyOffers, acceptOffer, rejectOffer } from '../../services/offerService';
import { OfferCard } from '../../components/OfferCard';
import { FundEscrowModal } from '../../components/escrow/FundEscrowModal';
import { Button } from '../../components/ui/Button';
import { Spinner } from '../../components/ui/Spinner';
import { EmptyState } from '../../components/ui/EmptyState';
import type { Offer } from '../../types';

export function BuyerOffers() {
  const [offers, setOffers] = useState<Offer[]>([]);
  const [loading, setLoading] = useState(true);
  const [statusFilter, setStatusFilter] = useState<string>('all');
  const [error, setError] = useState<string | null>(null);
  const [actionLoadingId, setActionLoadingId] = useState<string | null>(null);

  const [fundModalOpen, setFundModalOpen] = useState(false);
  const [selectedOffer, setSelectedOffer] = useState<Offer | null>(null);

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
          'Failed to load offers.'
      );
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => {
    fetchOffers();
  }, [fetchOffers]);

  const handleAccept = async (offerId: string) => {
    try {
      setActionLoadingId(offerId);
      setError(null);
      const updated = await acceptOffer(offerId);
      setOffers((prev) => prev.map((o) => (o.id === offerId ? updated : o)));
      setSelectedOffer(updated);
      setFundModalOpen(true);
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to accept offer.'
      );
    } finally {
      setActionLoadingId(null);
    }
  };

  const handleReject = async (offerId: string) => {
    try {
      setActionLoadingId(offerId);
      setError(null);
      const updated = await rejectOffer(offerId);
      setOffers((prev) => prev.map((o) => (o.id === offerId ? updated : o)));
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to reject offer.'
      );
    } finally {
      setActionLoadingId(null);
    }
  };

  const handleFund = (offer: Offer) => {
    setSelectedOffer(offer);
    setFundModalOpen(true);
  };

  const tabs: { label: string; value: string }[] = [
    { label: 'All Offers', value: 'all' },
    { label: 'Pending', value: 'pending' },
    { label: 'Accepted', value: 'accepted' },
    { label: 'Rejected', value: 'rejected' },
  ];

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white tracking-tight">Received Offers</h1>
          <p className="text-slate-400 text-sm mt-1">
            Review seller proposals, exchange EIP-712 consent, and fund V2/V3 escrow deals.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={fetchOffers}
            leftIcon={<RefreshCw className="w-4 h-4" />}
          >
            Refresh
          </Button>
          <Button
            size="sm"
            disabled
            title="Select an accepted seller offer below to sign EIP-712 consent and fund escrow."
            leftIcon={<ShieldCheck className="w-4 h-4" />}
          >
            Select Accepted Offer to Fund
          </Button>
        </div>
      </div>

      <div className="flex items-center gap-1 border-b border-slate-800 pb-2">
        {tabs.map((tab) => (
          <button
            key={tab.value}
            onClick={() => setStatusFilter(tab.value)}
            className={`px-3 py-1.5 text-sm font-medium rounded-lg transition-colors ${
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
              ? 'You have not received any seller offers yet. Post a requirement to attract sellers.'
              : `No offers with status "${statusFilter}".`
          }
          action={
            <Button
              variant="secondary"
              size="sm"
              disabled
              title="Accept a seller proposal first to create a bilateral EIP-712 escrow agreement."
              leftIcon={<ShieldCheck className="w-4 h-4" />}
            >
              Accept an Offer to Fund Escrow
            </Button>
          }
        />
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {offers.map((offer) => (
            <OfferCard
              key={offer.id}
              offer={offer}
              viewerRole="buyer"
              onAccept={handleAccept}
              onReject={handleReject}
              onFund={handleFund}
              loading={actionLoadingId === offer.id}
            />
          ))}
        </div>
      )}

      <FundEscrowModal
        open={fundModalOpen}
        onClose={() => {
          setFundModalOpen(false);
          setSelectedOffer(null);
        }}
        offerId={selectedOffer?.id}
        sellerId={selectedOffer?.seller_id}
        amountEth={selectedOffer?.price_eth}
        tokenSymbol={selectedOffer?.currency || 'ETH'}
        tokenDecimals={selectedOffer?.token_decimals ?? (selectedOffer?.currency === 'ETH' || !selectedOffer?.currency ? 18 : 6)}
        tokenAddress={selectedOffer?.token_address ?? undefined}
        amountBaseUnits={selectedOffer?.price_base_units ?? undefined}
        dealChainId={selectedOffer?.chain_id ?? undefined}
        deliveryDeadline={selectedOffer?.delivery_deadline}
        terms={selectedOffer?.terms}
        onSuccess={() => {
          fetchOffers();
        }}
      />
    </div>
  );
}
