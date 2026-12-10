import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { execFileSync } from 'node:child_process';
import {
  JS_MAX_SAFE_INTEGER_BIGINT,
  UNIX_TIMESTAMP_MAX,
  UNIX_TIMESTAMP_MAX_STR,
  formatLocalDateInput,
  formatUnixSecondsToDatetimeLocal,
  formatUnixTimestampDisplay,
  parseDateInputToLocalUnixSeconds,
  parseDatetimeLocalToUnixSeconds,
} from '../utils/numeric.ts';
import { formatDealDeadlineDisplay } from '../services/escrowService.ts';
import { getTokenAvailabilityDisplay } from '../utils/tokenStatus.ts';
import { getAuthenticatedLandingRoute } from '../utils/authRouting.ts';
import type { EscrowToken } from '../types/index.ts';

function makeToken(overrides: Partial<EscrowToken> = {}): EscrowToken {
  return {
    chain_id: 31337,
    token_address: '0x0000000000000000000000000000000000000000',
    symbol: 'ETH',
    name: 'Ethereum',
    decimals: 18,
    token_type: 'NATIVE',
    is_native: true,
    is_enabled: true,
    operator_funding_permitted: true,
    on_chain_allowed: true,
    is_funding_permitted: true,
    can_fund: true,
    trust_level: 'VERIFIED',
    verification_failure_reason: null,
    verified_at: 1796900000,
    ...overrides,
  };
}

describe('Phase .10.34 Post-Integration Remediation Regression Suite', () => {
  describe('AUD-10.33-01: Frontend token availability labels vs fail-closed gating', () => {
    it('distinguishes Fundable, Disabled, Unavailable, and Pending Verification cleanly', () => {
      assert.equal(getTokenAvailabilityDisplay(makeToken()).badgeLabel, 'Fundable');

      const disabled = getTokenAvailabilityDisplay(
        makeToken({ is_enabled: false, operator_funding_permitted: false, can_fund: false })
      );
      assert.equal(disabled.badgeLabel, 'Disabled');
      assert.match(disabled.blockReason, /disabled by operator configuration/i);

      const pending = getTokenAvailabilityDisplay(
        makeToken({
          on_chain_allowed: false,
          is_funding_permitted: false,
          can_fund: false,
          trust_level: 'CONFIGURED',
        })
      );
      assert.equal(pending.badgeLabel, 'Pending Verification');
      assert.match(pending.blockReason, /pending/i);

      const failed = getTokenAvailabilityDisplay(
        makeToken({
          symbol: 'USDC',
          on_chain_allowed: false,
          is_funding_permitted: false,
          can_fund: false,
          trust_level: 'FAILED',
          verification_failure_reason: 'Token not allowed on V3 contract',
        })
      );
      assert.equal(failed.badgeLabel, 'Unavailable');
      assert.match(failed.blockReason, /Token not allowed on V3 contract/);
    });
  });

  describe('AUD-10.33-02: LoginPage render-navigation elimination & role routing', () => {
    it('routes buyer, seller, unauthenticated, and expired states cleanly without render-time navigate()', () => {
      const loginSrc = fs.readFileSync('src/pages/LoginPage.tsx', 'utf8');

      // Structural checks: navigate() must NOT be called unconditionally inside component render body
      assert.match(loginSrc, /useEffect\(/);
      assert.doesNotMatch(loginSrc, /if\s*\(\s*user\s*\)\s*\{[^}]*navigate\(/);
      assert.doesNotMatch(loginSrc, /navigate\(\s*['"]\/buyer['"]\s*\)/);
      assert.match(loginSrc, /navigate\(landingRoute,\s*\{\s*replace:\s*true\s*\}\)/);
      assert.match(loginSrc, /getAuthenticatedLandingRoute/);
    });

    it('computes idempotent buyer/seller landing routes in authRouting helper', () => {
      // Unauthenticated / invalid / expired session state stays on login page
      assert.equal(getAuthenticatedLandingRoute(null), null);
      assert.equal(getAuthenticatedLandingRoute(undefined), null);

      // Authenticated buyer and seller resolve to respective dashboards
      assert.equal(getAuthenticatedLandingRoute({ primary_role: 'buyer' }), '/buyer');
      assert.equal(getAuthenticatedLandingRoute({ primary_role: 'seller' }), '/seller');

      // Repeated evaluations produce identical idempotent targets
      assert.equal(getAuthenticatedLandingRoute({ primary_role: 'seller' }), '/seller');
      assert.equal(getAuthenticatedLandingRoute({ primary_role: 'buyer' }), '/buyer');
    });
  });

  describe('AUD-10.32-01: Calendar date-only input semantics across timezones', () => {
    it('interprets YYYY-MM-DD as local calendar end-of-day (23:59:59) without UTC day shifting', () => {
      const timezones = ['UTC', 'Asia/Kolkata', 'America/Los_Angeles', 'Europe/London'];
      const calendarCases = ['2026-12-15', '2026-01-31', '2026-12-31', '2028-02-29'];

      for (const tz of timezones) {
        const script = `
          import assert from 'node:assert/strict';
          import { formatLocalDateInput, parseDateInputToLocalUnixSeconds } from './src/utils/numeric.ts';

          for (const dateStr of ${JSON.stringify(calendarCases)}) {
            const ts = parseDateInputToLocalUnixSeconds(dateStr, 'delivery_deadline');
            const d = new Date(ts * 1000);
            const [y, m, day] = dateStr.split('-').map(Number);
            assert.equal(d.getFullYear(), y, 'Year mismatch in ' + ${JSON.stringify(tz)});
            assert.equal(d.getMonth() + 1, m, 'Month mismatch in ' + ${JSON.stringify(tz)});
            assert.equal(d.getDate(), day, 'Calendar day shifted in ' + ${JSON.stringify(tz)});
            assert.equal(d.getHours(), 23);
            assert.equal(d.getMinutes(), 59);
            assert.equal(d.getSeconds(), 59);
          }

          // Today + 1 local date via formatLocalDateInput(1) always matches the next local calendar day
          const tomorrowLocal = formatLocalDateInput(1);
          const tomorrowTs = parseDateInputToLocalUnixSeconds(tomorrowLocal, 'delivery_deadline');
          const dTomorrow = new Date(tomorrowTs * 1000);
          const formattedBack =
            String(dTomorrow.getFullYear()).padStart(4, '0') + '-' +
            String(dTomorrow.getMonth() + 1).padStart(2, '0') + '-' +
            String(dTomorrow.getDate()).padStart(2, '0');
          assert.equal(formattedBack, tomorrowLocal);
          assert.ok(tomorrowTs > Math.floor(Date.now() / 1000));
        `;
        execFileSync(
          process.execPath,
          ['--experimental-strip-types', '--input-type=module', '-e', script],
          { env: { ...process.env, TZ: tz }, stdio: 'pipe' }
        );
      }
    });

    it('rejects impossible calendar dates and non-date-only strings and verifies RequirementDetailPage integration', () => {
      for (const bad of [
        '',
        'not-a-date',
        '2026-02-29', // 2026 is not a leap year
        '2026-02-30',
        '2026-04-31',
        '2026-13-01',
        '2026-00-10',
        '2026-01-00',
        '2026-12-15T23:59:59Z',
        '2026/12/15',
      ]) {
        assert.throws(() => parseDateInputToLocalUnixSeconds(bad, 'delivery_deadline'));
      }

      const reqDetailSrc = fs.readFileSync('src/pages/RequirementDetailPage.tsx', 'utf8');
      assert.match(reqDetailSrc, /parseDateInputToLocalUnixSeconds\(/);
      assert.doesNotMatch(reqDetailSrc, /new Date\(offerForm\.delivery_deadline\)/);
      // Verify formatLocalDateInput produces valid YYYY-MM-DD accepted by parseDateInputToLocalUnixSeconds
      const localTomorrow = formatLocalDateInput(1);
      assert.match(localTomorrow, /^\d{4}-\d{2}-\d{2}$/);
      assert.ok(parseDateInputToLocalUnixSeconds(localTomorrow, 'delivery_deadline') > Math.floor(Date.now() / 1000));
    });
  });

  describe('AUD-10.32-02: Year-digit symmetry, lifecycle date rendering, and DST fallback determinism', () => {
    it('enforces symmetric 1970-9999 4-digit year range for datetime-local formatting', () => {
      // Year 10000 UTC timestamp (253402387200 = 10000-01-02T00:00:00Z) exceeds 4-digit datetime-local range
      assert.throws(
        () => formatUnixSecondsToDatetimeLocal('253402387200', 'deadline'),
        /HTML datetime-local 4-digit year range/
      );
      // Year 9999 safe sample round-trips cleanly
      const year9999Safe = 253402214400; // 9999-12-31T00:00:00Z
      const formatted = formatUnixSecondsToDatetimeLocal(year9999Safe, 'deadline');
      assert.equal(parseDatetimeLocalToUnixSeconds(formatted, 'deadline'), year9999Safe);
      // Huge JS_DATE_MAX-exceeding timestamps still match /exceeds JavaScript Date/
      assert.throws(
        () => formatUnixSecondsToDatetimeLocal(UNIX_TIMESTAMP_MAX_STR, 'deadline'),
        /exceeds JavaScript Date/
      );
    });

    it('uses safe formatUnixTimestampDisplay for oversized timestamps and lifecycle history', () => {
      assert.equal(formatUnixTimestampDisplay(null), 'Unavailable');
      assert.equal(formatUnixTimestampDisplay(UNIX_TIMESTAMP_MAX_STR), `Unix ${UNIX_TIMESTAMP_MAX_STR}`);
      assert.notEqual(formatUnixTimestampDisplay(1850000000, 'locale'), 'Invalid Date');
      assert.notEqual(formatUnixTimestampDisplay(1850000000, 'date'), 'Invalid Date');

      const modalSrc = fs.readFileSync('src/components/escrow/TransactionDetailModal.tsx', 'utf8');
      assert.doesNotMatch(modalSrc, /new Date\(history\.current_deadline \* 1000\)/);
      assert.doesNotMatch(modalSrc, /new Date\(am\.delivery_deadline \* 1000\)/);
      assert.match(modalSrc, /formatUnixTimestampDisplay\(history\.current_deadline/);
      assert.match(modalSrc, /formatUnixTimestampDisplay\(am\.delivery_deadline/);
    });

    it('documents and handles DST fall-back ambiguous wall-clock times deterministically', () => {
      const script = `
        import assert from 'node:assert/strict';
        import { formatUnixSecondsToDatetimeLocal, parseDatetimeLocalToUnixSeconds } from './src/utils/numeric.ts';
        // 2026-11-01 01:30 in America/Los_Angeles occurs twice; ECMAScript resolves consistently.
        const ts = parseDatetimeLocalToUnixSeconds('2026-11-01T01:30', 'deadline');
        assert.equal(Number.isInteger(ts), true);
        assert.equal(formatUnixSecondsToDatetimeLocal(ts, 'deadline'), '2026-11-01T01:30');
      `;
      execFileSync(
        process.execPath,
        ['--experimental-strip-types', '--input-type=module', '-e', script],
        { env: { ...process.env, TZ: 'America/Los_Angeles' }, stdio: 'pipe' }
      );
    });
  });

  describe('Phase .10.36: AUD-10.35-01 & Date Display Regression Coverage', () => {
    it('handles normal, zero, null/undefined, invalid, non-finite, max-Date, and >Date timestamps safely', () => {
      // Normal timestamp
      const normalTs = 1850000000;
      const expectedLocale = new Date(normalTs * 1000).toLocaleString();
      const expectedDate = new Date(normalTs * 1000).toLocaleDateString();
      assert.equal(formatUnixTimestampDisplay(normalTs, 'locale'), expectedLocale);
      assert.equal(formatUnixTimestampDisplay(normalTs, 'date'), expectedDate);

      // Zero minimum supported timestamp renders cleanly as Unix epoch
      assert.equal(formatUnixTimestampDisplay(0, 'locale'), new Date(0).toLocaleString());
      assert.equal(formatUnixTimestampDisplay(0, 'date'), new Date(0).toLocaleDateString());

      // Null and undefined return consistent 'Unavailable'
      assert.equal(formatUnixTimestampDisplay(null, 'locale'), 'Unavailable');
      assert.equal(formatUnixTimestampDisplay(undefined, 'date'), 'Unavailable');

      // Invalid numeric/string/boolean values never throw or synthesize valid dates
      for (const bad of [-1, -100, 1.5, true, false, '', 'not-a-timestamp', '0123']) {
        assert.equal(formatUnixTimestampDisplay(bad as unknown as number, 'locale'), 'Unavailable');
      }
      assert.equal(
        formatUnixTimestampDisplay(JS_MAX_SAFE_INTEGER_BIGINT + 1n, 'locale'),
        formatUnixTimestampDisplay((JS_MAX_SAFE_INTEGER_BIGINT + 1n).toString(), 'locale')
      );

      // Non-finite values return 'Unavailable'
      for (const nonFinite of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
        assert.equal(formatUnixTimestampDisplay(nonFinite, 'locale'), 'Unavailable');
        assert.equal(formatUnixTimestampDisplay(nonFinite, 'date'), 'Unavailable');
      }

      // Maximum supported ECMAScript Date timestamp (8_640_000_000_000n) formats cleanly without 'Invalid Date'
      const jsDateMax = 8_640_000_000_000n;
      const jsDateMaxOut = formatUnixTimestampDisplay(jsDateMax, 'locale');
      assert.notEqual(jsDateMaxOut, 'Invalid Date');
      assert.notEqual(jsDateMaxOut, 'Unavailable');
      assert.equal(jsDateMaxOut, new Date(Number(jsDateMax) * 1000).toLocaleString());

      // Timestamps above JS Date range (up to 2^63 - 1) format deterministically as 'Unix <exact>'
      const aboveDate = jsDateMax + 1n;
      assert.equal(formatUnixTimestampDisplay(aboveDate, 'locale'), `Unix ${aboveDate.toString()}`);
      assert.equal(formatUnixTimestampDisplay(UNIX_TIMESTAMP_MAX, 'date'), `Unix ${UNIX_TIMESTAMP_MAX_STR}`);

      // Above signed 64-bit backend domain (2^63) fails closed to 'Unavailable'
      assert.equal(formatUnixTimestampDisplay((UNIX_TIMESTAMP_MAX + 1n).toString(), 'locale'), 'Unavailable');
    });

    it('protects against seconds/milliseconds confusion and keeps extension & offer display consistent', () => {
      const deadlineSec = 1797013799; // 2026-12-11
      const wrongMsInput = deadlineSec * 1000;
      // Seconds vs mistakenly pre-multiplied milliseconds must not collapse to the same date string
      assert.notEqual(
        formatUnixTimestampDisplay(deadlineSec, 'date'),
        formatUnixTimestampDisplay(wrongMsInput, 'date')
      );

      // Extension history locale formatting & deal display helper match identically
      assert.equal(
        formatUnixTimestampDisplay(deadlineSec, 'locale'),
        formatDealDeadlineDisplay({ deadline_ts: deadlineSec, deadline_ts_exact: String(deadlineSec) }, 'locale')
      );
      assert.equal(
        formatUnixTimestampDisplay(deadlineSec, 'date'),
        formatDealDeadlineDisplay({ deadline_ts: deadlineSec, deadline_ts_exact: String(deadlineSec) }, 'date')
      );

      // Source checks confirming OfferCard.tsx and TransactionDetailModal.tsx contain no remaining raw * 1000 Date calls
      const offerCardSrc = fs.readFileSync('src/components/OfferCard.tsx', 'utf8');
      assert.doesNotMatch(offerCardSrc, /new Date\(o\.delivery_deadline \* 1000\)/);
      assert.match(offerCardSrc, /formatUnixTimestampDisplay\(o\.delivery_deadline,\s*'date'\)/);

      const modalSrc = fs.readFileSync('src/components/escrow/TransactionDetailModal.tsx', 'utf8');
      assert.doesNotMatch(modalSrc, /new Date\(ext\.old_deadline \* 1000\)/);
      assert.doesNotMatch(modalSrc, /new Date\(ext\.new_deadline \* 1000\)/);
      assert.match(modalSrc, /formatUnixTimestampDisplay\(ext\.old_deadline,\s*'locale'\)/);
      assert.match(modalSrc, /formatUnixTimestampDisplay\(ext\.new_deadline,\s*'locale'\)/);
    });
  });
});
