import { useEffect, useState, useCallback, type FormEvent } from 'react';
import { Plus, RefreshCw, AlertCircle, ClipboardList, Coins, CheckCircle2, Ban } from 'lucide-react';
import { useAuth } from '../../context/AuthContext';
import { createRequirement, listBuyerRequirements } from '../../services/requirementService';
import { listEscrowTokens } from '../../services/escrowService';
import { parseDecimalToExactBackendFloat } from '../../utils/numeric';
import { getTokenAvailabilityDisplay } from '../../utils/tokenStatus';
import { RequirementCard } from '../../components/RequirementCard';
import { Button } from '../../components/ui/Button';
import { Card } from '../../components/ui/Card';
import { Badge } from '../../components/ui/Badge';
import { Modal } from '../../components/ui/Modal';
import { Spinner } from '../../components/ui/Spinner';
import { EmptyState } from '../../components/ui/EmptyState';
import type { EscrowToken, Requirement } from '../../types';

const CATEGORIES = ['Software', 'Design', 'Marketing', 'Consulting', 'Writing', 'Engineering', 'Other'];

export function BuyerRequirements() {
  const { user } = useAuth();
  const [requirements, setRequirements] = useState<Requirement[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Chain-scoped token registry state
  const [tokens, setTokens] = useState<EscrowToken[]>([]);
  const [tokenChainId, setTokenChainId] = useState<number | null>(null);
  const [tokensLoading, setTokensLoading] = useState(true);
  const [tokensError, setTokensError] = useState<string | null>(null);

  // Create Requirement modal
  const [createOpen, setCreateOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [form, setForm] = useState({
    title: '',
    description: '',
    category: 'Software',
    keywords: '',
    currency: 'ETH',
    budgetMin: '',
    budgetMax: '',
  });

  const loadRequirements = useCallback(async () => {
    if (!user?.id) return;
    setLoading(true);
    setError(null);
    try {
      const res = await listBuyerRequirements(user.id, { page: 1, page_size: 50 });
      setRequirements(res.items || []);
    } catch (err: unknown) {
      setError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to load your requirements.'
      );
    } finally {
      setLoading(false);
    }
  }, [user?.id]);

  const loadTokens = useCallback(async () => {
    setTokensLoading(true);
    setTokensError(null);
    try {
      const res = await listEscrowTokens();
      setTokens(res.tokens || []);
      setTokenChainId(res.chain_id);
      const firstEnabled = res.tokens.find((t) => t.is_enabled && t.can_fund) || res.tokens[0];
      if (firstEnabled) {
        setForm((prev) => ({ ...prev, currency: prev.currency || firstEnabled.symbol }));
      }
    } catch (err: unknown) {
      setTokensError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          'Failed to load supported escrow tokens from backend registry.'
      );
    } finally {
      setTokensLoading(false);
    }
  }, []);

  useEffect(() => {
    loadRequirements();
    loadTokens();
  }, [loadRequirements, loadTokens]);

  const selectedToken = tokens.find((t) => t.symbol.toUpperCase() === form.currency.toUpperCase()) || null;
  const selectedDecimals = selectedToken?.decimals ?? (form.currency === 'ETH' ? 18 : 6);

  async function handleCreate(e: FormEvent) {
    e.preventDefault();
    setFormError(null);

    if (selectedToken && (!selectedToken.is_enabled || !selectedToken.can_fund)) {
      setFormError(getTokenAvailabilityDisplay(selectedToken).blockReason);
      return;
    }

    setSubmitting(true);
    try {
      let budgetMin: number | undefined;
      let budgetMax: number | undefined;

      if (form.budgetMin.trim()) {
        budgetMin = parseDecimalToExactBackendFloat(form.budgetMin, selectedDecimals, {
          allowZero: true,
          fieldName: 'Minimum budget',
        }).numericValue;
      }
      if (form.budgetMax.trim()) {
        budgetMax = parseDecimalToExactBackendFloat(form.budgetMax, selectedDecimals, {
          allowZero: true,
          fieldName: 'Maximum budget',
        }).numericValue;
      }
      if (budgetMin !== undefined && budgetMax !== undefined && budgetMax < budgetMin) {
        throw new Error('Maximum budget must be greater than or equal to minimum budget.');
      }

      const created = await createRequirement({
        title: form.title.trim(),
        description: form.description.trim(),
        category: form.category,
        keywords: form.keywords.trim() || undefined,
        currency: selectedToken ? selectedToken.symbol : form.currency,
        token_address: selectedToken?.token_address ?? undefined,
        token_decimals: selectedToken?.decimals ?? undefined,
        budget_min: budgetMin,
        budget_max: budgetMax,
      });

      setRequirements((prev) => [created, ...prev]);
      setCreateOpen(false);
      setForm({
        title: '',
        description: '',
        category: 'Software',
        keywords: '',
        currency: selectedToken?.symbol || 'ETH',
        budgetMin: '',
        budgetMax: '',
      });
    } catch (err: unknown) {
      setFormError(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
          (err as Error)?.message ??
          'Failed to post requirement.'
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white tracking-tight">My Requirements</h1>
          <p className="text-slate-400 text-sm mt-1">
            Publish multi-token service or goods requirements backed by CipherTrade escrow.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={() => {
              loadRequirements();
              loadTokens();
            }}
            leftIcon={<RefreshCw className="w-4 h-4" />}
          >
            Refresh
          </Button>
          <Button size="sm" onClick={() => setCreateOpen(true)} leftIcon={<Plus className="w-4 h-4" />}>
            Post Requirement
          </Button>
        </div>
      </div>

      {/* Supported Registry Assets Card */}
      <Card className="space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2 text-sm font-semibold text-white">
            <Coins className="w-4 h-4 text-cyan-400" />
            <span>
              Backend Token Registry {tokenChainId ? `(Chain ${tokenChainId})` : ''}
            </span>
          </div>
          {tokensLoading && <Spinner size="sm" />}
        </div>

        {tokensError ? (
          <div className="p-3 rounded-lg bg-red-950/40 border border-red-500/20 text-red-300 text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{tokensError}</span>
          </div>
        ) : tokens.length === 0 && !tokensLoading ? (
          <p className="text-xs text-slate-400">No tokens configured in the backend registry.</p>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            {tokens.map((tok) => {
              const availability = getTokenAvailabilityDisplay(tok);
              return (
              <div
                key={`${tok.chain_id}-${tok.symbol}`}
                className={`p-3 rounded-lg border text-xs space-y-1 ${
                  tok.can_fund
                    ? 'bg-slate-900/60 border-slate-800'
                    : 'bg-slate-950/60 border-amber-500/30 opacity-75'
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-white">
                    {tok.symbol} ({tok.decimals} dec)
                  </span>
                  <Badge variant={availability.badgeVariant}>
                    {tok.can_fund ? (
                      <CheckCircle2 className="w-3 h-3 mr-1 inline" />
                    ) : (
                      <Ban className="w-3 h-3 mr-1 inline" />
                    )}
                    {availability.badgeLabel}
                  </Badge>
                </div>
                <p className="text-[11px] text-slate-400 truncate font-mono">
                  {tok.is_native ? 'Native Asset (ETH)' : tok.token_address}
                </p>
                {!tok.can_fund && tok.verification_failure_reason && (
                  <p className="text-[10px] text-amber-300">{tok.verification_failure_reason}</p>
                )}
              </div>
              );
            })}
          </div>
        )}
      </Card>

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
      ) : requirements.length === 0 ? (
        <EmptyState
          icon={<ClipboardList className="w-10 h-10 text-slate-500" />}
          title="No Requirements Posted Yet"
          description="Post your first requirement in ETH, USDC, or USDT to receive seller proposals."
          action={
            <Button size="sm" onClick={() => setCreateOpen(true)} leftIcon={<Plus className="w-4 h-4" />}>
              Post Requirement
            </Button>
          }
        />
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {requirements.map((r) => (
            <RequirementCard key={r.id} requirement={r} linkPrefix="/buyer" />
          ))}
        </div>
      )}

      {/* Post Requirement Modal */}
      <Modal open={createOpen} onClose={() => setCreateOpen(false)} title="Post Escrow Requirement" size="md">
        <form onSubmit={handleCreate} className="space-y-4">
          {formError && (
            <div className="p-3 rounded-lg bg-red-950/40 border border-red-500/20 text-red-300 text-xs flex items-center gap-2">
              <AlertCircle className="w-4 h-4 shrink-0" />
              <span>{formError}</span>
            </div>
          )}

          <div>
            <label className="block text-sm font-medium text-slate-300 mb-1">Title *</label>
            <input
              type="text"
              value={form.title}
              onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))}
              required
              minLength={5}
              maxLength={256}
              placeholder="e.g. Smart Contract Security Review"
              className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-sm font-medium text-slate-300 mb-1">Category *</label>
              <select
                value={form.category}
                onChange={(e) => setForm((f) => ({ ...f, category: e.target.value }))}
                className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                {CATEGORIES.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label className="block text-sm font-medium text-slate-300 mb-1">Settlement Token *</label>
              <select
                value={form.currency}
                onChange={(e) => setForm((f) => ({ ...f, currency: e.target.value }))}
                disabled={tokensLoading || tokens.length === 0}
                className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                {tokens.length === 0 ? (
                  <option value="ETH">ETH (18 decimals)</option>
                ) : (
                  tokens.map((tok) => {
                    const availability = getTokenAvailabilityDisplay(tok);
                    return (
                      <option key={tok.symbol} value={tok.symbol} disabled={!tok.is_enabled || !tok.can_fund}>
                        {tok.symbol} ({tok.decimals} dec){availability.optionSuffix}
                      </option>
                    );
                  })
                )}
              </select>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-sm font-medium text-slate-300 mb-1">
                Min Budget ({form.currency})
              </label>
              <input
                type="text"
                inputMode="decimal"
                value={form.budgetMin}
                onChange={(e) => setForm((f) => ({ ...f, budgetMin: e.target.value }))}
                placeholder={form.currency === 'ETH' ? '0.1' : '50.00'}
                className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-slate-300 mb-1">
                Max Budget ({form.currency})
              </label>
              <input
                type="text"
                inputMode="decimal"
                value={form.budgetMax}
                onChange={(e) => setForm((f) => ({ ...f, budgetMax: e.target.value }))}
                placeholder={form.currency === 'ETH' ? '0.5' : '250.00'}
                className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
          </div>

          <div>
            <label className="block text-sm font-medium text-slate-300 mb-1">Description *</label>
            <textarea
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
              required
              minLength={10}
              rows={4}
              placeholder="Specify scope, acceptance deliverables, and timeline expectations..."
              className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500 resize-none"
            />
          </div>

          <div>
            <label className="block text-sm font-medium text-slate-300 mb-1">Keywords (optional)</label>
            <input
              type="text"
              value={form.keywords}
              onChange={(e) => setForm((f) => ({ ...f, keywords: e.target.value }))}
              placeholder="e.g. solidity, audit, typescript"
              className="w-full px-3 py-2 rounded-lg text-slate-100 bg-slate-900 border border-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="secondary" onClick={() => setCreateOpen(false)}>
              Cancel
            </Button>
            <Button type="submit" loading={submitting}>
              Publish Requirement
            </Button>
          </div>
        </form>
      </Modal>
    </div>
  );
}
