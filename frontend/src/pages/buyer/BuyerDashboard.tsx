import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowLeftRight, ClipboardList, FileText, ShieldCheck } from 'lucide-react';
import { useAuth } from '../../context/AuthContext';
import { useWallet } from '../../context/WalletContext';
import { listBuyerDeals } from '../../services/escrowService';
import { listBuyerRequirements } from '../../services/requirementService';
import { listMyOffers } from '../../services/offerService';
import { Card } from '../../components/ui/Card';
import { Button } from '../../components/ui/Button';
import { Spinner } from '../../components/ui/Spinner';

export function BuyerDashboard() {
  const { user } = useAuth();
  const { networkName, isConnected } = useWallet();
  const [loading, setLoading] = useState(true);
  const [counts, setCounts] = useState({ requirements: 0, offers: 0, deals: 0, fundedDeals: 0 });

  useEffect(() => {
    let active = true;
    async function loadSummary() {
      if (!user?.id) return;
      try {
        const [reqs, offs, deals] = await Promise.all([
          listBuyerRequirements(user.id, { page: 1, page_size: 1 }),
          listMyOffers({ page: 1, page_size: 1 }),
          listBuyerDeals({ page: 1, page_size: 20 }),
        ]);
        if (!active) return;
        const fundedCount = (deals.items || []).filter((d) => d.on_chain_state === 'FUNDED').length;
        setCounts({
          requirements: reqs.total ?? 0,
          offers: offs.total ?? 0,
          deals: deals.total ?? 0,
          fundedDeals: fundedCount,
        });
      } finally {
        if (active) setLoading(false);
      }
    }
    loadSummary();
    return () => {
      active = false;
    };
  }, [user?.id]);

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white tracking-tight">Buyer Dashboard</h1>
          <p className="text-slate-400 text-sm mt-1">
            Welcome back, {user?.display_name}. Wallet status: {isConnected ? networkName : 'Not Connected'}.
          </p>
        </div>
        <Link to="/buyer/requirements">
          <Button size="sm" leftIcon={<ShieldCheck className="w-4 h-4" />}>
            Post Requirement
          </Button>
        </Link>
      </div>

      {loading ? (
        <div className="flex justify-center py-12">
          <Spinner size="md" />
        </div>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <ClipboardList className="w-4 h-4 text-blue-400" /> My Requirements
            </div>
            <p className="text-2xl font-bold text-white">{counts.requirements}</p>
            <Link to="/buyer/requirements" className="text-xs text-cyan-400 hover:underline">
              Manage requirements →
            </Link>
          </Card>

          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <FileText className="w-4 h-4 text-cyan-400" /> Received Offers
            </div>
            <p className="text-2xl font-bold text-white">{counts.offers}</p>
            <Link to="/buyer/offers" className="text-xs text-cyan-400 hover:underline">
              Review & consent →
            </Link>
          </Card>

          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <ArrowLeftRight className="w-4 h-4 text-emerald-400" /> Total Escrow Deals
            </div>
            <p className="text-2xl font-bold text-white">{counts.deals}</p>
            <Link to="/buyer/transactions" className="text-xs text-cyan-400 hover:underline">
              View transactions →
            </Link>
          </Card>

          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <ShieldCheck className="w-4 h-4 text-amber-400" /> Active Funded Escrows
            </div>
            <p className="text-2xl font-bold text-white">{counts.fundedDeals}</p>
            <Link to="/buyer/transactions" className="text-xs text-cyan-400 hover:underline">
              Manage confirmations →
            </Link>
          </Card>
        </div>
      )}
    </div>
  );
}
