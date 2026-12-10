import { useEffect, useState, type FormEvent } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { ArrowLeft, Coins, Clock, Tag, DollarSign, AlertCircle } from 'lucide-react';
import { getRequirement } from '../services/requirementService';
import { createOffer, listOffersForRequirement, acceptOffer, rejectOffer } from '../services/offerService';
import { createOrGetConversation } from '../services/conversationService';
import { listEscrowTokens } from '../services/escrowService';
import {
  formatLocalDateInput,
  parseDateInputToLocalUnixSeconds,
  parseDecimalToExactBackendFloat,
} from '../utils/numeric';
import { getTokenAvailabilityDisplay } from '../utils/tokenStatus';
import { Card, CardTitle } from '../components/ui/Card';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Modal } from '../components/ui/Modal';
import { Spinner } from '../components/ui/Spinner';
import { OfferCard } from '../components/OfferCard';
import { FundEscrowModal } from '../components/escrow/FundEscrowModal';
import { useAuth } from '../context/AuthContext';
import type { Requirement, Offer, EscrowToken } from '../types';

export function RequirementDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { user } = useAuth();
  const navigate = useNavigate();
  const [req, setReq] = useState<Requirement | null>(null);
  const [offers, setOffers] = useState<Offer[]>([]);
  const [tokens, setTokens] = useState<EscrowToken[]>([]);
  const [loading, setLoading] = useState(true);
  const [offerModal, setOfferModal] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [offerForm, setOfferForm] = useState({ amount: '', delivery_deadline: '', terms: '' });
  const [minDateStr] = useState(() => formatLocalDateInput(1));

  // Escrow funding modal state
  const [fundModalOpen, setFundModalOpen] = useState(false);
  const [selectedOfferForFunding, setSelectedOfferForFunding] = useState<Offer | null>(null);
  const [actionLoadingId, setActionLoadingId] = useState<string | null>(null);

  const isSeller = user?.primary_role === 'seller';
  const isBuyer = user?.primary_role === 'buyer';
  const isOwner = isBuyer && req?.buyer_id === user?.id;

  useEffect(() => {
    if (!id) return;
    let active = true;

    async function load() {
      setLoading(true);
      try {
        const [r, tokenRes] = await Promise.all([
          getRequirement(id!),
          listEscrowTokens().catch(() => null),
        ]);
        if (!active) return;
        setReq(r);
        if (tokenRes?.tokens) {
          setTokens(tokenRes.tokens);
        }
        if (isBuyer && r.buyer_id === user?.id) {
          try {
            const o = await listOffersForRequirement(r.id);
            if (active) setOffers(o.items);
          } catch {
            // Non-fatal
          }
        }
      } catch {
        if (active) navigate(-1);
      } finally {
        if (active) setLoading(false);
      }
    }

    load();
    return () => {
      active = false;
    };
  }, [id, isBuyer, navigate, user?.id]);

  const activeSymbol = (req?.currency || 'ETH').toUpperCase();
  const matchedToken = tokens.find((t) => t.symbol.toUpperCase() === activeSymbol);
  const activeDecimals = req?.token_decimals ?? matchedToken?.decimals ?? (activeSymbol === 'ETH' ? 18 : 6);
  const tokenUnavailable = matchedToken ? !matchedToken.is_enabled || !matchedToken.can_fund : false;

  async function handleOffer(e: FormEvent) {
    e.preventDefault();
    if (!id || !req) return;
    setSaving(true);
    setError('');
    try {
      const { numericValue: numericAmount } = parseDecimalToExactBackendFloat(
        offerForm.amount,
        activeDecimals,
        {
          allowZero: false,
          fieldName: 'Offer price',
        }
      );
      const deadline = parseDateInputToLocalUnixSeconds(
        offerForm.delivery_deadline,
        'Delivery deadline'
      );
      if (deadline <= Math.floor(Date.now() / 1000)) {
        throw new Error('Delivery deadline must be in the future.');
      }

      await createOffer({
        requirement_id: req.id,
        amount: numericAmount,
        price_eth: activeSymbol === 'ETH' ? numericAmount : undefined,
        currency: activeSymbol,
        token_address: matchedToken?.token_address ?? req.token_address ?? undefined,
        token_decimals: activeDecimals,
        delivery_deadline: deadline,
        terms: offerForm.terms,
      });

      setOfferModal(false);
      setOfferForm({ amount: '', delivery_deadline: '', terms: '' });
      if (isOwner) {
        const o = await listOffersForRequirement(req.id);
        setOffers(o.items);
      }
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          (err as Error)?.message ??
          'Failed to submit offer.'
      );
    } finally {
      setSaving(false);
    }
  }

  async function handleAccept(offerId: string) {
    try {
      setActionLoadingId(offerId);
      const updated = await acceptOffer(offerId);
      setOffers((prev) => prev.map((o) => (o.id === offerId ? updated : o)));
      setSelectedOfferForFunding(updated);
      setFundModalOpen(true);
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to accept offer.'
      );
    } finally {
      setActionLoadingId(null);
    }
  }

  async function handleReject(offerId: string) {
    try {
      setActionLoadingId(offerId);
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
  }

  function handleTriggerFund(offer: Offer) {
    setSelectedOfferForFunding(offer);
    setFundModalOpen(true);
  }

  async function handleMessage() {
    if (!req) return;
    try {
      const conv = await createOrGetConversation({ recipient_id: req.buyer_id });
      const prefix = user?.primary_role === 'seller' ? '/seller' : '/buyer';
      navigate(`${prefix}/conversations/${conv.id}`);
    } catch {
      // Ignore navigation errors
    }
  }

  if (loading) {
    return (
      <div className="flex justify-center py-20">
        <Spinner size="lg" />
      </div>
    );
  }
  if (!req) return null;

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <button
        onClick={() => navigate(-1)}
        className="flex items-center gap-2 text-slate-400 hover:text-white transition-colors text-sm"
      >
        <ArrowLeft className="w-4 h-4" />
        Back
      </button>

      {error && !offerModal && (
        <div className="flex items-start gap-2 text-sm text-red-400 bg-red-500/10 border border-red-500/20 rounded px-3 py-2">
          <AlertCircle className="w-4 h-4 flex-shrink-0 mt-0.5" />
          <span>{error}</span>
        </div>
      )}

      <Card>
        <div className="flex items-start justify-between gap-4 mb-4">
          <CardTitle className="text-xl">{req.title}</CardTitle>
          <div className="flex items-center gap-2">
            <Badge variant="info">{activeSymbol}</Badge>
            <Badge variant={req.status === 'active' ? 'success' : 'default'}>{req.status}</Badge>
          </div>
        </div>
        <p className="text-slate-300 leading-relaxed mb-5">{req.description}</p>
        <div className="flex flex-wrap gap-4 text-sm">
          <span className="flex items-center gap-1.5 text-slate-400">
            <Tag className="w-4 h-4 text-blue-400" />
            {req.category}
          </span>
          {req.keywords && (
            <span className="flex items-center gap-1.5 text-slate-400">
              <Tag className="w-3 h-3" />
              Keywords: {req.keywords}
            </span>
          )}
          {(req.budget_min != null || req.budget_max != null) && (
            <span className="flex items-center gap-1.5 text-slate-400">
              <DollarSign className="w-4 h-4 text-cyan-400" />
              {req.budget_min != null && req.budget_max != null
                ? `Budget: ${req.budget_min}–${req.budget_max} ${activeSymbol}`
                : req.budget_min != null
                  ? `Min: ${req.budget_min} ${activeSymbol}`
                  : `Max: ${req.budget_max} ${activeSymbol}`}
            </span>
          )}
          <span className="flex items-center gap-1.5 text-slate-400">
            <Clock className="w-4 h-4" />
            Posted {new Date(req.created_at).toLocaleDateString()}
          </span>
        </div>

        {tokenUnavailable && matchedToken && (
          <div className="mt-4 p-2.5 rounded-lg bg-amber-950/30 border border-amber-500/30 text-amber-300 text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{getTokenAvailabilityDisplay(matchedToken).blockReason}</span>
          </div>
        )}

        {isSeller && req.status === 'active' && (
          <div className="flex gap-3 mt-6">
            <Button
              leftIcon={<Coins className="w-4 h-4" />}
              disabled={tokenUnavailable}
              onClick={() => setOfferModal(true)}
            >
              Submit Offer ({activeSymbol})
            </Button>
            <Button variant="secondary" onClick={handleMessage}>
              Message Buyer
            </Button>
          </div>
        )}
      </Card>

      {isOwner && offers.length > 0 && (
        <div>
          <h2 className="text-lg font-semibold text-white mb-3">Offers Received ({offers.length})</h2>
          <div className="grid md:grid-cols-2 gap-4">
            {offers.map((o) => (
              <OfferCard
                key={o.id}
                offer={o}
                viewerRole="buyer"
                onAccept={handleAccept}
                onReject={handleReject}
                onFund={handleTriggerFund}
                loading={actionLoadingId === o.id}
              />
            ))}
          </div>
        </div>
      )}

      {/* Submit Offer Modal */}
      <Modal open={offerModal} onClose={() => setOfferModal(false)} title={`Submit Offer (${activeSymbol})`} size="md">
        <form onSubmit={handleOffer} className="space-y-4">
          {error && (
            <div className="flex items-start gap-2 text-sm text-red-400 bg-red-500/10 border border-red-500/20 rounded px-3 py-2">
              <AlertCircle className="w-4 h-4 flex-shrink-0 mt-0.5" />
              {error}
            </div>
          )}
          <div>
            <label className="block text-sm font-medium text-slate-300 mb-1.5">
              Price ({activeSymbol}, max {activeDecimals} decimals) *
            </label>
            <input
              type="text"
              inputMode="decimal"
              value={offerForm.amount}
              onChange={(e) => setOfferForm((f) => ({ ...f, amount: e.target.value }))}
              required
              placeholder={activeSymbol === 'ETH' ? '0.1' : '100.00'}
              className="w-full px-3 py-2.5 rounded-lg text-slate-100 placeholder-slate-500 focus:outline-none focus:ring-2 transition-all"
              style={{ background: 'rgba(15,32,68,0.8)', border: '1px solid rgba(59,130,246,0.2)' }}
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-slate-300 mb-1.5">Delivery Deadline *</label>
            <input
              type="date"
              value={offerForm.delivery_deadline}
              onChange={(e) => setOfferForm((f) => ({ ...f, delivery_deadline: e.target.value }))}
              required
              min={minDateStr}
              className="w-full px-3 py-2.5 rounded-lg text-slate-100 focus:outline-none focus:ring-2 transition-all"
              style={{
                background: 'rgba(15,32,68,0.8)',
                border: '1px solid rgba(59,130,246,0.2)',
                colorScheme: 'dark',
              }}
            />
            <p className="text-xs text-slate-400 mt-1">
              Interpreted as 23:59:59 in your local timezone on the selected calendar date.
            </p>
          </div>
          <div>
            <label className="block text-sm font-medium text-slate-300 mb-1.5">Proposal Terms *</label>
            <textarea
              value={offerForm.terms}
              onChange={(e) => setOfferForm((f) => ({ ...f, terms: e.target.value }))}
              required
              minLength={10}
              rows={4}
              placeholder="Describe deliverables, milestones, and acceptance criteria..."
              className="w-full px-3 py-2.5 rounded-lg text-slate-100 placeholder-slate-500 focus:outline-none focus:ring-2 transition-all resize-none"
              style={{ background: 'rgba(15,32,68,0.8)', border: '1px solid rgba(59,130,246,0.2)' }}
            />
          </div>
          <div className="flex gap-3 justify-end pt-2">
            <Button variant="secondary" type="button" onClick={() => setOfferModal(false)}>
              Cancel
            </Button>
            <Button type="submit" loading={saving}>
              Submit Offer
            </Button>
          </div>
        </form>
      </Modal>

      {/* Fund Escrow Modal */}
      <FundEscrowModal
        open={fundModalOpen}
        onClose={() => {
          setFundModalOpen(false);
          setSelectedOfferForFunding(null);
        }}
        offerId={selectedOfferForFunding?.id}
        sellerId={selectedOfferForFunding?.seller_id}
        amountEth={selectedOfferForFunding?.price_eth}
        tokenSymbol={selectedOfferForFunding?.currency || activeSymbol}
        tokenDecimals={selectedOfferForFunding?.token_decimals ?? activeDecimals}
        tokenAddress={selectedOfferForFunding?.token_address ?? matchedToken?.token_address ?? undefined}
        amountBaseUnits={selectedOfferForFunding?.price_base_units ?? undefined}
        dealChainId={selectedOfferForFunding?.chain_id ?? undefined}
        deliveryDeadline={selectedOfferForFunding?.delivery_deadline}
        terms={selectedOfferForFunding?.terms}
        onSuccess={() => {
          if (req) {
            listOffersForRequirement(req.id).then((o) => setOffers(o.items)).catch(() => {});
          }
        }}
      />
    </div>
  );
}
