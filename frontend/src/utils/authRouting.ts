import type { User } from '../types/index.ts';

/**
 * Resolve post-authentication landing route strictly from verified user role metadata.
 * Returns `null` when no authenticated user is present (unauthenticated / expired session).
 */
export function getAuthenticatedLandingRoute(
  user: Pick<User, 'primary_role'> | null | undefined
): string | null {
  if (!user) return null;
  return user.primary_role === 'seller' ? '/seller' : '/buyer';
}
