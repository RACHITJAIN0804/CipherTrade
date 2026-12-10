import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowLeftRight, FileText, ShieldCheck, ShoppingBag } from 'lucide-react';
import { useAuth } from '../../context/AuthContext';
import { useWallet } from '../../context/WalletContext';
import { listSellerDeals } from '../../services/escrowService';
import { listMyOffers } from '../../services/offerService';
import { Card } from '../../components/ui/Card';
import { Button } from '../../components/ui/Button';
import { Spinner } from '../../components/ui/Spinner';

export function SellerDashboard() {
  const { user } = useAuth();
  const { networkName, isConnected } = useWallet();
  const [loading, setLoading] = useState(true);
  const [counts, setCounts] = useState({ offers: 0, acceptedOffers: 0, deals: 0, readyWithdraw: 0 });

  useEffect(() => {
    let active = true;
    async function loadSummary() {
      if (!user?.id) return;
      try {
        const [offs, deals] = await Promise.all([
          listMyOffers({ page: 1, page_size: 20 }),
          listSellerDeals({ page: 1, page_size: 20 }),
        ]);
        if (!active) return;
        const accepted = (offs.items || []).filter((o) => o.status === 'accepted').length;
        const confirmed = (deals.items || []).filter((d) => d.on_chain_state === 'CONFIRMED').length;
        setCounts({
          offers: offs.total ?? 0,
          acceptedOffers: accepted,
          deals: deals.total ?? 0,
          readyWithdraw: confirmed,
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
          <h1 className="text-2xl font-bold text-white tracking-tight">Seller Dashboard</h1>
          <p className="text-slate-400 text-sm mt-1">
            Welcome back, {user?.display_name}. Wallet status: {isConnected ? networkName : 'Not Connected'}.
          </p>
        </div>
        <Link to="/seller/marketplace">
          <Button size="sm" leftIcon={<ShoppingBag className="w-4 h-4" />}>
            Browse Marketplace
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
              <FileText className="w-4 h-4 text-blue-400" /> Submitted Offers
            </div>
            <p className="text-2xl font-bold text-white">{counts.offers}</p>
            <Link to="/seller/offers" className="text-xs text-cyan-400 hover:underline">
              View offers →
            </Link>
          </Card>

          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <ShieldCheck className="w-4 h-4 text-amber-400" /> Accepted (Needs Consent)
            </div>
            <p className="text-2xl font-bold text-white">{counts.acceptedOffers}</p>
            <Link to="/seller/offers" className="text-xs text-cyan-400 hover:underline">
              Review & sign EIP-712 →
            </Link>
          </Card>

          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <ArrowLeftRight className="w-4 h-4 text-cyan-400" /> Escrow Deals
            </div>
            <p className="text-2xl font-bold text-white">{counts.deals}</p>
            <Link to="/seller/transactions" className="text-xs text-cyan-400 hover:underline">
              Manage escrows →
            </Link>
          </Card>

          <Card className="space-y-1">
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <ShieldCheck className="w-4 h-4 text-emerald-400" /> Ready to Withdraw
            </div>
            <p className="text-2xl font-bold text-white">{counts.readyWithdraw}</p>
            <Link to="/seller/transactions" className="text-xs text-cyan-400 hover:underline">
              Withdraw payments →
            </Link>
          </Card>
        </div>
      )}
    </div>
  );
}
