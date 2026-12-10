import { Link } from 'react-router-dom';
import { Card } from './ui/Card';
import { Badge } from './ui/Badge';
import { Calendar, DollarSign, Tag } from 'lucide-react';
import { formatTokenUnitsExact } from '../utils/numeric';
import type { Requirement } from '../types';

function statusVariant(s: string) {
  return s === 'active' ? 'success' : s === 'closed' ? 'default' : 'warning';
}

interface Props {
  requirement: Requirement;
  linkPrefix?: string;
}

export function RequirementCard({ requirement: r, linkPrefix = '' }: Props) {
  const symbol = r.currency || 'ETH';
  const decimals = r.token_decimals ?? (symbol === 'ETH' ? 18 : 6);

  const minDisplay =
    r.budget_min_base_units !== null && r.budget_min_base_units !== undefined
      ? formatTokenUnitsExact(r.budget_min_base_units, decimals)
      : r.budget_min != null
        ? String(r.budget_min)
        : null;

  const maxDisplay =
    r.budget_max_base_units !== null && r.budget_max_base_units !== undefined
      ? formatTokenUnitsExact(r.budget_max_base_units, decimals)
      : r.budget_max != null
        ? String(r.budget_max)
        : null;

  return (
    <Card hover className="flex flex-col gap-3">
      <div className="flex items-start justify-between gap-3">
        <div className="flex-1 min-w-0">
          <Link
            to={`${linkPrefix}/marketplace/${r.id}`}
            className="text-white font-semibold hover:text-cyan-400 transition-colors line-clamp-2"
          >
            {r.title}
          </Link>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <Badge variant="info">{symbol}</Badge>
          <Badge variant={statusVariant(r.status) as 'success' | 'default' | 'warning'}>{r.status}</Badge>
        </div>
      </div>
      <p className="text-sm text-slate-400 line-clamp-2">{r.description}</p>
      <div className="flex flex-wrap items-center gap-3 text-xs text-slate-500">
        <span className="flex items-center gap-1">
          <Tag className="w-3 h-3" />
          {r.category}
        </span>
        {(minDisplay !== null || maxDisplay !== null) && (
          <span className="flex items-center gap-1">
            <DollarSign className="w-3 h-3" />
            {minDisplay !== null && maxDisplay !== null
              ? `${minDisplay}–${maxDisplay} ${symbol}`
              : minDisplay !== null
                ? `From ${minDisplay} ${symbol}`
                : `Up to ${maxDisplay} ${symbol}`}
          </span>
        )}
        <span className="flex items-center gap-1">
          <Calendar className="w-3 h-3" />
          {new Date(r.created_at).toLocaleDateString()}
        </span>
      </div>
    </Card>
  );
}
