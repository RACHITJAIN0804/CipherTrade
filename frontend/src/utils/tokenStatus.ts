import type { EscrowToken } from '../types';

export interface TokenAvailabilityDisplay {
  badgeLabel: 'Fundable' | 'Disabled' | 'Unavailable' | 'Pending Verification';
  badgeVariant: 'success' | 'warning';
  optionSuffix: string;
  blockReason: string;
}

/**
 * Derive clear UI availability labels from a backend EscrowToken without weakening fail-closed
 * `is_enabled` / `can_fund` guards. Distinguishes operator-disabled, on-chain failed,
 * and unverified CONFIGURED tokens.
 */
export function getTokenAvailabilityDisplay(token: EscrowToken): TokenAvailabilityDisplay {
  if (token.is_enabled && token.can_fund) {
    return {
      badgeLabel: 'Fundable',
      badgeVariant: 'success',
      optionSuffix: '',
      blockReason: '',
    };
  }

  if (!token.is_enabled || !token.operator_funding_permitted) {
    return {
      badgeLabel: 'Disabled',
      badgeVariant: 'warning',
      optionSuffix: ' — Disabled',
      blockReason: `${token.symbol} funding is currently disabled by operator configuration on chain ${token.chain_id}.`,
    };
  }

  const trust = String(token.trust_level || '').toUpperCase();
  if (trust === 'CONFIGURED') {
    return {
      badgeLabel: 'Pending Verification',
      badgeVariant: 'warning',
      optionSuffix: ' — Pending Verification',
      blockReason: `${token.symbol} on-chain verification is pending on chain ${token.chain_id}.`,
    };
  }

  const detail = token.verification_failure_reason ? `: ${token.verification_failure_reason}` : '.';
  return {
    badgeLabel: 'Unavailable',
    badgeVariant: 'warning',
    optionSuffix: ' — Unavailable',
    blockReason: `${token.symbol} failed on-chain registry verification on chain ${token.chain_id}${detail}`,
  };
}
