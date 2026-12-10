import { formatUnits, parseUnits } from 'ethers';

export const UINT256_MAX = (1n << 256n) - 1n;
export const UINT256_MAX_STR = UINT256_MAX.toString();

export const UNIX_TIMESTAMP_MAX = (1n << 63n) - 1n;
export const UNIX_TIMESTAMP_MAX_STR = UNIX_TIMESTAMP_MAX.toString();

export const JS_MAX_SAFE_INTEGER_BIGINT = BigInt(Number.MAX_SAFE_INTEGER);
export const ETH_SENTINEL_ADDRESS = '0x0000000000000000000000000000000000000000' as const;

const CANONICAL_UINT_RE = /^(0|[1-9]\d*)$/;
const DECIMAL_INPUT_RE = /^(0|[1-9]\d*)(\.\d+)?$/;

export interface UintBoundsOptions {
  allowZero?: boolean;
  max?: bigint;
}

/**
 * Parse a uint256 value strictly as a JavaScript BigInt without ever passing through Number float coercion.
 * Rejects booleans, NaN, Infinity, floats, unsafe JS Numbers (> MAX_SAFE_INTEGER),
 * scientific notation, whitespace, signs, leading zeroes, and out-of-range values.
 */
export function parseExactUint256(
  value: unknown,
  fieldName = 'value',
  options: UintBoundsOptions = {}
): bigint {
  const { allowZero = false, max = UINT256_MAX } = options;

  if (value === null || value === undefined) {
    throw new Error(`${fieldName} is required.`);
  }
  if (typeof value === 'boolean') {
    throw new Error(`${fieldName} cannot be a boolean.`);
  }

  let parsed: bigint;
  if (typeof value === 'bigint') {
    parsed = value;
  } else if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      throw new Error(`${fieldName} must be a finite integer, got ${value}.`);
    }
    if (!Number.isInteger(value)) {
      throw new Error(`${fieldName} cannot be a floating-point number, got ${value}.`);
    }
    if (value < 0) {
      throw new Error(`${fieldName} cannot be negative: ${value}.`);
    }
    if (!Number.isSafeInteger(value)) {
      throw new Error(
        `${fieldName} (${value}) exceeds JavaScript Number.MAX_SAFE_INTEGER and must be passed as a decimal string or BigInt.`
      );
    }
    parsed = BigInt(value);
  } else if (typeof value === 'string') {
    if (!value) {
      throw new Error(`${fieldName} cannot be an empty string.`);
    }
    if (!CANONICAL_UINT_RE.test(value)) {
      throw new Error(
        `${fieldName} must be an exact non-negative base-10 integer string (no whitespace, signs, decimals, leading zeroes, or scientific notation): "${value}".`
      );
    }
    parsed = BigInt(value);
  } else {
    throw new Error(`${fieldName} has unsupported type "${typeof value}".`);
  }

  const minVal = allowZero ? 0n : 1n;
  if (parsed < minVal) {
    throw new Error(
      allowZero
        ? `${fieldName} cannot be negative: ${parsed.toString()}.`
        : `${fieldName} must be strictly greater than zero.`
    );
  }
  if (parsed > max) {
    throw new Error(`${fieldName} (${parsed.toString()}) exceeds maximum allowed bound (${max.toString()}).`);
  }
  return parsed;
}

/**
 * Parse an integer within [min, max] AND ensure it is safely representable as a JavaScript number (<= MAX_SAFE_INTEGER).
 */
export function parseSafeJsInt(
  value: unknown,
  fieldName = 'value',
  options: UintBoundsOptions = {}
): number {
  const big = parseExactUint256(value, fieldName, options);
  if (big > JS_MAX_SAFE_INTEGER_BIGINT) {
    throw new Error(`${fieldName} (${big.toString()}) exceeds JavaScript Number.MAX_SAFE_INTEGER.`);
  }
  return Number(big);
}

/**
 * Parse a persisted or request Unix timestamp strictly within the backend signed 64-bit domain [min, 2^63 - 1].
 */
export function parseUnixTimestamp(
  value: unknown,
  fieldName = 'deadline',
  options: { allowZero?: boolean } = {}
): bigint {
  return parseExactUint256(value, fieldName, {
    allowZero: options.allowZero ?? false,
    max: UNIX_TIMESTAMP_MAX,
  });
}

// Maximum Unix seconds representable by ECMAScript Date (+/- 8.64e15 ms)
const JS_DATE_MAX_UNIX_SECONDS = 8_640_000_000_000n;
const DATETIME_LOCAL_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/;
const DATE_INPUT_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function pad4(n: number): string {
  return String(n).padStart(4, '0');
}

/**
 * Format positive integer Unix seconds into a browser-local HTML `<input type="datetime-local">` value.
 * Preserves seconds (`:SS`) when non-zero so timestamps do not lose precision on round-trip.
 * Enforces symmetric 4-digit year bounds (`[1970, 9999]`) matching HTML `<input type="datetime-local">`.
 */
export function formatUnixSecondsToDatetimeLocal(
  unixSeconds: number | bigint | string,
  fieldName = 'deadline'
): string {
  const secBig = parseUnixTimestamp(unixSeconds, fieldName, { allowZero: false });
  if (secBig > JS_DATE_MAX_UNIX_SECONDS) {
    throw new Error(
      `${fieldName} (${secBig.toString()}) exceeds JavaScript Date representable range.`
    );
  }
  const d = new Date(Number(secBig) * 1000);
  if (Number.isNaN(d.getTime())) {
    throw new Error(`${fieldName} (${secBig.toString()}) produced an invalid Date.`);
  }
  const fullYear = d.getFullYear();
  if (fullYear < 1970 || fullYear > 9999) {
    throw new Error(
      `${fieldName} year (${fullYear}) is outside HTML datetime-local 4-digit year range (1970-9999).`
    );
  }
  const datePart = `${pad4(fullYear)}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  const timePart = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  const secs = d.getSeconds();
  return secs === 0 ? `${datePart}T${timePart}` : `${datePart}T${timePart}:${pad2(secs)}`;
}

/**
 * Parse an HTML `<input type="datetime-local">` wall-clock string strictly in local timezone
 * and return integer Unix seconds (exact truncation policy: milliseconds are always 0 -> Math.trunc(ms / 1000)).
 *
 * DST limitation: HTML `datetime-local` carries no UTC offset designator. Spring-forward gaps
 * are rejected via exact component round-trip verification; fall-back ambiguous wall-clock times
 * follow ECMAScript `new Date(year, monthIndex, day, hour, minute, second)` offset selection.
 */
export function parseDatetimeLocalToUnixSeconds(
  localStr: string,
  fieldName = 'deadline'
): number {
  if (typeof localStr !== 'string') {
    throw new Error(`${fieldName} must be a datetime-local string.`);
  }
  const trimmed = localStr.trim();
  if (!trimmed) {
    throw new Error(`${fieldName} is required.`);
  }
  const match = DATETIME_LOCAL_RE.exec(trimmed);
  if (!match) {
    throw new Error(
      `${fieldName} must be a valid local date/time (YYYY-MM-DDTHH:mm or YYYY-MM-DDTHH:mm:ss).`
    );
  }
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = match[6] ? Number(match[6]) : 0;

  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || second > 59) {
    throw new Error(`${fieldName} contains out-of-range calendar or time components.`);
  }

  const d = new Date(year, month - 1, day, hour, minute, second, 0);
  if (year >= 0 && year < 100) {
    d.setFullYear(year);
  }
  if (
    Number.isNaN(d.getTime()) ||
    d.getFullYear() !== year ||
    d.getMonth() + 1 !== month ||
    d.getDate() !== day ||
    d.getHours() !== hour ||
    d.getMinutes() !== minute ||
    d.getSeconds() !== second
  ) {
    throw new Error(`${fieldName} represents an invalid calendar date or nonexistent DST time: "${trimmed}".`);
  }

  const unixSeconds = Math.trunc(d.getTime() / 1000);
  parseUnixTimestamp(unixSeconds, fieldName, { allowZero: false });
  if (unixSeconds > Number.MAX_SAFE_INTEGER) {
    throw new Error(`${fieldName} exceeds JavaScript MAX_SAFE_INTEGER.`);
  }
  return unixSeconds;
}

/**
 * Parse an HTML `<input type="date">` (`YYYY-MM-DD`) calendar value as the user's local
 * end-of-day wall-clock instant (`23:59:59` local time), returning integer Unix seconds.
 * Avoids `new Date("YYYY-MM-DD")` UTC-midnight shifting across negative/positive timezones
 * and rejects impossible calendar dates (e.g. Feb 29 on non-leap years, Apr 31).
 */
export function parseDateInputToLocalUnixSeconds(
  dateStr: string,
  fieldName = 'delivery_deadline'
): number {
  if (typeof dateStr !== 'string') {
    throw new Error(`${fieldName} must be a YYYY-MM-DD calendar date string.`);
  }
  const trimmed = dateStr.trim();
  if (!trimmed) {
    throw new Error(`${fieldName} is required.`);
  }
  const match = DATE_INPUT_RE.exec(trimmed);
  if (!match) {
    throw new Error(`${fieldName} must be a valid local calendar date (YYYY-MM-DD).`);
  }
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);

  if (month < 1 || month > 12 || day < 1 || day > 31) {
    throw new Error(`${fieldName} contains out-of-range calendar components: "${trimmed}".`);
  }

  const d = new Date(year, month - 1, day, 23, 59, 59, 0);
  if (year >= 0 && year < 100) {
    d.setFullYear(year);
  }
  if (
    Number.isNaN(d.getTime()) ||
    d.getFullYear() !== year ||
    d.getMonth() + 1 !== month ||
    d.getDate() !== day ||
    d.getHours() !== 23 ||
    d.getMinutes() !== 59 ||
    d.getSeconds() !== 59
  ) {
    throw new Error(`${fieldName} represents an invalid calendar date: "${trimmed}".`);
  }

  const unixSeconds = Math.trunc(d.getTime() / 1000);
  parseUnixTimestamp(unixSeconds, fieldName, { allowZero: false });
  if (unixSeconds > Number.MAX_SAFE_INTEGER) {
    throw new Error(`${fieldName} exceeds JavaScript MAX_SAFE_INTEGER.`);
  }
  return unixSeconds;
}

/**
 * Format an exact Unix timestamp without throwing or returning "Invalid Date".
 * - null/undefined or invalid/out-of-domain inputs return 'Unavailable'.
 * - Valid timestamps above JavaScript Date range (<= 2^63 - 1) return 'Unix <exact>'.
 */
export function formatUnixTimestampDisplay(
  timestamp: number | bigint | string | null | undefined,
  mode: 'locale' | 'date' = 'locale'
): string {
  if (timestamp === null || timestamp === undefined) {
    return 'Unavailable';
  }
  let exact: bigint;
  try {
    exact = parseUnixTimestamp(timestamp, 'timestamp', { allowZero: true });
  } catch {
    return 'Unavailable';
  }
  if (exact > JS_DATE_MAX_UNIX_SECONDS) {
    return `Unix ${exact.toString()}`;
  }
  const d = new Date(Number(exact) * 1000);
  if (Number.isNaN(d.getTime())) {
    return `Unix ${exact.toString()}`;
  }
  return mode === 'date' ? d.toLocaleDateString() : d.toLocaleString();
}

/**
 * Format a local calendar date `YYYY-MM-DD` offset by `daysFromToday` without UTC `.toISOString()` shift.
 */
export function formatLocalDateInput(daysFromToday = 0): string {
  const d = new Date();
  d.setDate(d.getDate() + daysFromToday);
  return `${pad4(d.getFullYear())}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

/**
 * Normalize an exact integer/uint256 field for JSON boundaries without BigInt serialization failure.
 * Values > JS_MAX_SAFE_INTEGER (or when alwaysString is true) are encoded as exact base-10 strings.
 */
export function toJsonSafeUint256(
  value: unknown,
  fieldName = 'value',
  options: UintBoundsOptions & { alwaysString?: boolean } = {}
): number | string {
  const big = parseExactUint256(value, fieldName, options);
  if (options.alwaysString || big > JS_MAX_SAFE_INTEGER_BIGINT) {
    return big.toString();
  }
  return Number(big);
}

/**
 * Normalize an arbitrary object tree before JSON.stringify so any BigInt values are converted to base-10 strings.
 */
export function serializeWithBigIntStrings(payload: unknown): string {
  return JSON.stringify(payload, (_key, val) => (typeof val === 'bigint' ? val.toString() : val));
}

/**
 * Parse a human-readable decimal token string (e.g. "100.50" USDC) to an exact base-unit BigInt string.
 * Avoids floating-point arithmetic completely via string validation + ethers.parseUnits().
 */
export function parseTokenAmountToBaseUnits(
  rawAmount: string,
  decimals: number,
  options: { allowZero?: boolean; fieldName?: string } = {}
): { baseUnits: bigint; baseUnitsStr: string } {
  const { allowZero = false, fieldName = 'amount' } = options;

  if (typeof decimals !== 'number' || !Number.isInteger(decimals) || decimals < 0 || decimals > 255) {
    throw new Error(`Invalid token decimals "${decimals}".`);
  }
  if (typeof rawAmount !== 'string') {
    throw new Error(`${fieldName} must be provided as a decimal string.`);
  }
  const trimmed = rawAmount.trim();
  if (!trimmed) {
    throw new Error(`${fieldName} is required.`);
  }
  if (!DECIMAL_INPUT_RE.test(trimmed)) {
    throw new Error(
      `${fieldName} must be a valid positive decimal value (no negative signs, commas, or scientific notation).`
    );
  }

  const dotIdx = trimmed.indexOf('.');
  if (dotIdx !== -1) {
    const fracLen = trimmed.length - dotIdx - 1;
    if (fracLen > decimals) {
      throw new Error(
        `${fieldName} has ${fracLen} decimal places, exceeding token precision of ${decimals} decimals.`
      );
    }
  }

  const baseUnits = parseUnits(trimmed, decimals);
  if (!allowZero && baseUnits <= 0n) {
    throw new Error(`${fieldName} must be strictly greater than zero.`);
  }
  if (baseUnits > UINT256_MAX) {
    throw new Error(`${fieldName} exceeds uint256 maximum.`);
  }

  return {
    baseUnits,
    baseUnitsStr: baseUnits.toString(),
  };
}

/**
 * Format an exact base-unit integer or string to human-readable token units without Number coercion.
 */
export function formatTokenUnitsExact(
  baseUnits: bigint | string | number,
  decimals: number,
  options: { trimTrailingZeros?: boolean } = {}
): string {
  if (typeof decimals !== 'number' || !Number.isInteger(decimals) || decimals < 0 || decimals > 255) {
    throw new Error(`Invalid token decimals "${decimals}".`);
  }
  const exact = parseExactUint256(baseUnits, 'base_units', { allowZero: true });
  const formatted = formatUnits(exact, decimals);
  if (options.trimTrailingZeros === false) {
    return formatted;
  }
  if (formatted.includes('.')) {
    const cleaned = formatted.replace(/\.?0+$/, '');
    return cleaned || '0';
  }
  return formatted;
}

/**
 * Compute exact V3 protocol fee and seller net payout matching Solidity Math.mulDiv(amount, feeBps, 10000).
 */
export function computeV3FeeBreakdown(
  baseUnits: bigint | string | number,
  feeBps: number,
  decimals: number
): {
  grossBaseUnits: bigint;
  feeBaseUnits: bigint;
  netSellerBaseUnits: bigint;
  feePercentFormatted: string;
  grossFormatted: string;
  feeFormatted: string;
  netSellerFormatted: string;
} {
  if (!Number.isInteger(feeBps) || feeBps < 0 || feeBps > 500) {
    throw new Error(`Invalid fee_bps "${feeBps}". Expected integer in [0, 500].`);
  }
  const gross = parseExactUint256(baseUnits, 'amount_base_units', { allowZero: true });
  const fee = (gross * BigInt(feeBps)) / 10000n;
  const net = gross - fee;
  const pct = (feeBps / 100).toFixed(2).replace(/\.?0+$/, '') + '%';

  return {
    grossBaseUnits: gross,
    feeBaseUnits: fee,
    netSellerBaseUnits: net,
    feePercentFormatted: pct,
    grossFormatted: formatTokenUnitsExact(gross, decimals),
    feeFormatted: formatTokenUnitsExact(fee, decimals),
    netSellerFormatted: formatTokenUnitsExact(net, decimals),
  };
}

/**
 * Validate numeric decimal amount input string safely and return an exact string representation suitable for forms.
 */
export function normalizeDecimalAmountInput(raw: string, decimals: number): string {
  const { baseUnits } = parseTokenAmountToBaseUnits(raw, decimals, { allowZero: false });
  return formatTokenUnitsExact(baseUnits, decimals);
}

function finiteNonNegativeNumberToPlainDecimal(n: number): string {
  const s = String(n);
  if (!/[eE]/.test(s)) return s;
  const match = /^(\d+)(?:\.(\d+))?[eE]([+-]?\d+)$/.exec(s);
  if (!match) {
    throw new Error(`Unsupported float representation: ${s}`);
  }
  const [, intPart, fracPart = '', expStr] = match;
  const exp = Number(expStr);
  const digits = intPart + fracPart;
  const pointPos = intPart.length + exp;
  if (pointPos <= 0) {
    return `0.${'0'.repeat(-pointPos)}${digits}`;
  }
  if (pointPos >= digits.length) {
    return `${digits}${'0'.repeat(pointPos - digits.length)}`;
  }
  return `${digits.slice(0, pointPos)}.${digits.slice(pointPos)}`;
}

/**
 * Validate and convert a decimal amount string for legacy float-based marketplace schemas
 * (RequirementCreate / OfferCreate). Rejects IEEE-754 float precision loss before submission.
 * Limitation: backend marketplace create schemas currently accept JSON `float`, which caps
 * exact representable significant digits at IEEE-754 binary64 precision (~15-17 digits).
 */
export function parseDecimalToExactBackendFloat(
  rawAmount: string,
  decimals: number,
  options: { allowZero?: boolean; fieldName?: string } = {}
): {
  numericValue: number;
  normalizedDecimal: string;
  baseUnits: bigint;
  baseUnitsStr: string;
} {
  const { allowZero = false, fieldName = 'amount' } = options;
  const { baseUnits, baseUnitsStr } = parseTokenAmountToBaseUnits(rawAmount, decimals, {
    allowZero,
    fieldName,
  });
  const normalizedDecimal = formatTokenUnitsExact(baseUnits, decimals);
  const numericValue = Number(normalizedDecimal);

  if (!Number.isFinite(numericValue) || numericValue < 0 || (!allowZero && numericValue <= 0)) {
    throw new Error(`${fieldName} could not be represented as a valid finite numeric amount.`);
  }

  const plainFromFloat = finiteNonNegativeNumberToPlainDecimal(numericValue);
  const dotIdx = plainFromFloat.indexOf('.');
  const fracLen = dotIdx === -1 ? 0 : plainFromFloat.length - dotIdx - 1;
  if (fracLen > decimals) {
    throw new Error(
      `${fieldName} (${normalizedDecimal}) exceeds backend float precision for ${decimals} decimals.`
    );
  }
  const roundTrippedUnits = parseUnits(plainFromFloat, decimals);
  if (roundTrippedUnits !== baseUnits) {
    throw new Error(
      `${fieldName} (${normalizedDecimal}) loses sub-unit precision in IEEE-754 float transport supported by the marketplace API. Reduce significant digits and retry.`
    );
  }

  return {
    numericValue,
    normalizedDecimal,
    baseUnits,
    baseUnitsStr,
  };
}
