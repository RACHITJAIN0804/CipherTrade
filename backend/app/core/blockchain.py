"""
Blockchain connectivity and contract helper module for CipherTrade.

Connects to the local/configured Ethereum RPC node (Anvil in development)
via Web3.py, reliably resolves ABI artifacts across execution directories,
and provides access to the CipherTradeEscrow contract.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from web3 import Web3
from web3.contract import Contract

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# Scoped local-development Anvil defaults — NEVER valid on non-local chains
ANVIL_DEFAULT_V1_CONTRACT_ADDRESS: str = Web3.to_checksum_address(
    "0x5FbDB2315678afecb367f032d93F642f64180aa3"
)
ANVIL_DEFAULT_V2_CONTRACT_ADDRESS: str = Web3.to_checksum_address(
    "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512"
)
ANVIL_DEFAULT_V3_CONTRACT_ADDRESS: str = Web3.to_checksum_address(
    "0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0"
)
ANVIL_DEFAULT_TREASURY_ADDRESS: str = Web3.to_checksum_address(
    "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65"
)
ZERO_ADDRESS: str = "0x0000000000000000000000000000000000000000"
MAX_V3_FEE_BPS: int = 500
SUPPORTED_CHAIN_IDS: tuple[int, ...] = (31337, 11155111)

# Cached on-chain parity checks keyed by
#   (chain_id, normalized_rpc_endpoint_hash, v3_contract, expected_treasury, expected_fee_bps)
# storing (on_chain_treasury, on_chain_fee_bps, checked_at_monotonic).
_v3_parity_cache: dict[Tuple[int, str, str, str, int], Tuple[str, int, float]] = {}
_v3_parity_cache_lock = threading.Lock()
_v3_parity_key_locks: dict[Tuple[int, str, str, str, int], threading.Lock] = {}


def clear_v3_parity_cache() -> None:
    """Clear cached on-chain V3 treasury/feeBps parity check results."""
    with _v3_parity_cache_lock:
        _v3_parity_cache.clear()


def _get_parity_key_lock(cache_key: Tuple[int, str, str, str, int]) -> threading.Lock:
    """Return a per-key lock so concurrent parity checks/evictions serialize cleanly per key."""
    with _v3_parity_cache_lock:
        lock = _v3_parity_key_locks.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            _v3_parity_key_locks[cache_key] = lock
        return lock


def normalize_rpc_endpoint_identity(rpc_url: str) -> str:
    """
    Compute an opaque SHA-256 identity for an RPC endpoint URL.
    Strips embedded userinfo credentials and canonicalizes scheme/host/port/path so
    different endpoints never share parity cache entries while secrets are never stored or logged.
    """
    raw = (rpc_url or "").strip()
    if not raw:
        return hashlib.sha256(b"").hexdigest()
    parsed = urlsplit(raw)
    if parsed.scheme and parsed.hostname:
        host = parsed.hostname.lower()
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port is not None and not ((parsed.scheme.lower() == "https" and port == 443) or (parsed.scheme.lower() == "http" and port == 80)):
            netloc = f"{host}:{port}"
        else:
            netloc = host
        path = parsed.path.rstrip("/") or ""
        canonical = urlunsplit((parsed.scheme.lower(), netloc, path, parsed.query, ""))
    else:
        canonical = raw.rstrip("/")
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_SECRET_QUERY_KEY_RE = re.compile(
    r"^(?:api[-_]?key|key|token|secret|auth|password|pass|pwd|access[-_]?token|project[-_]?id|sig|signature|credential)$",
    re.IGNORECASE,
)
_SECRET_NS_SEGMENT_RE = re.compile(
    r"^(?:v1|v2|v3|key|keys|apikey|api[-_]?key|token|tokens|auth|secret|secrets|project|projects|rpc[-_]?key|node|tenant)$",
    re.IGNORECASE,
)
_SAFE_NS_CHILD_SEGMENTS = frozenset(
    {"eth", "sepolia", "anvil", "mainnet", "rpc", "jsonrpc", "http", "ws", "health", "status", "eth_sepolia"}
)
_HEX_TOKEN_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{16,}$")
_UUID_LIKE_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_PREFIXED_SECRET_RE = re.compile(r"^(?:sk|pk|rk|ak|pat|tok|key)[_-][A-Za-z0-9._-]{6,}$", re.IGNORECASE)
_CREDENTIAL_PAYLOAD_RE = re.compile(
    r"^(?=.*[-_=./])(?=.*(?:secret|token|apikey|api[-_]?key|password|passwd|credential))[A-Za-z0-9._=/-]{12,}$",
    re.IGNORECASE,
)
_HTTP_URL_IN_TEXT_RE = re.compile(
    r"https?://(?:(?<=://)\[[0-9a-fA-F:]+\]|\[REDACTED(?:_INVALID_RPC_URL)?\]|[^\s'\"<>\]\)}])+",
    re.IGNORECASE,
)
_QUERY_SECRET_IN_TEXT_RE = re.compile(
    r"([?&](?:api[-_]?key|key|token|secret|auth|password|pass|pwd|access[-_]?token|project[-_]?id|sig|signature|credential)=)([^&\s'\"<>\]\)}]+)",
    re.IGNORECASE,
)


def _decode_component_bounded(value: Optional[str], max_passes: int = 2) -> str:
    """Safely percent-decode a temporary inspection string without mutating runtime URLs."""
    cur = value or ""
    for _ in range(max_passes):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _is_single_token_secret(cand: str, prev_decoded: Optional[str]) -> bool:
    if not cand:
        return False
    if _HEX_TOKEN_RE.match(cand) or _UUID_LIKE_RE.match(cand) or _PREFIXED_SECRET_RE.match(cand):
        return True
    if "=" in cand or ":" in cand:
        return True
    if prev_decoded and _SECRET_NS_SEGMENT_RE.match(prev_decoded):
        if cand.lower() not in _SAFE_NS_CHILD_SEGMENTS:
            return True
    if _CREDENTIAL_PAYLOAD_RE.match(cand) and cand.lower() not in _SAFE_NS_CHILD_SEGMENTS:
        return True
    if len(cand) >= 20 and re.fullmatch(r"[A-Za-z0-9._-]+", cand):
        has_digit = any(c.isdigit() for c in cand)
        has_upper = any(c.isupper() for c in cand)
        has_lower = any(c.islower() for c in cand)
        if (has_digit and (has_lower or has_upper)) or (has_upper and has_lower) or "_" in cand:
            return True
    return False


def _is_secret_path_segment(segment: str, prev_segment: Optional[str]) -> bool:
    if not segment:
        return False
    prev_decoded = _decode_component_bounded(prev_segment) if prev_segment else None
    # Bounded 2-pass decoding catches single/double percent-encoding without nested-encoding DoS risk.
    seg_decoded = _decode_component_bounded(segment)
    if _is_single_token_secret(segment, prev_decoded) or _is_single_token_secret(seg_decoded, prev_decoded):
        return True
    if "/" in seg_decoded:
        # Advance previous-segment context across encoded slash boundaries (e.g., v3%2F<key>).
        sub_prev = prev_decoded
        for sub in seg_decoded.split("/"):
            if not sub:
                continue
            if _is_single_token_secret(sub, sub_prev):
                return True
            sub_prev = sub
    return False


def _is_secret_query_param(key: str, value: str) -> bool:
    key_decoded = _decode_component_bounded(key).strip()
    if _SECRET_QUERY_KEY_RE.match(key_decoded):
        return True
    for val in ((value or "").strip(), _decode_component_bounded(value).strip()):
        if not val:
            continue
        if (
            _HEX_TOKEN_RE.match(val)
            or _UUID_LIKE_RE.match(val)
            or _PREFIXED_SECRET_RE.match(val)
            or _CREDENTIAL_PAYLOAD_RE.match(val)
        ):
            return True
        if len(val) >= 20 and re.fullmatch(r"[A-Za-z0-9._-]+", val):
            if any(c.isdigit() for c in val) or any(c.isupper() for c in val):
                return True
    return False


def sanitize_rpc_url(rpc_url: Optional[str]) -> str:
    """
    Redact embedded credentials (userinfo, API-key path segments, and secret query parameters)
    from an RPC URL before external exposure in HTTP responses, diagnostics, or logs.

    Malformed or non-HTTP(S) values fail safely to a constant redacted placeholder.
    """
    raw = (rpc_url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return "[REDACTED_INVALID_RPC_URL]"
    try:
        parsed = urlsplit(raw)
    except Exception:
        return "[REDACTED_INVALID_RPC_URL]"

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return "[REDACTED_INVALID_RPC_URL]"

    try:
        host = parsed.hostname
        port = parsed.port
    except Exception:
        return "[REDACTED_INVALID_RPC_URL]"

    if not host:
        return "[REDACTED_INVALID_RPC_URL]"

    host_clean = host.lower()
    if ":" in host_clean and not host_clean.startswith("["):
        host_fmt = f"[{host_clean}]"
    else:
        host_fmt = host_clean
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt

    # Redact secret-bearing path segments without corrupting public RPC path slugs
    if parsed.path:
        raw_parts = parsed.path.split("/")
        redacted_parts: list[str] = []
        prev_non_empty: Optional[str] = None
        for idx, part in enumerate(raw_parts):
            if idx == 0 and part == "":
                redacted_parts.append("")
                continue
            if part == "":
                redacted_parts.append("")
                continue
            if _is_secret_path_segment(part, prev_non_empty):
                redacted_parts.append("[REDACTED]")
            else:
                redacted_parts.append(part)
            prev_non_empty = part
        clean_path = "/".join(redacted_parts)
    else:
        clean_path = ""

    # Redact secret query parameters while preserving non-secret parameters
    if parsed.query:
        q_pairs = parse_qsl(parsed.query, keep_blank_values=True)
        redacted_q: list[str] = []
        for k, v in q_pairs:
            if _is_secret_query_param(k, v):
                redacted_q.append(f"{k}=[REDACTED]")
            else:
                redacted_q.append(f"{k}={v}" if v != "" else k)
        clean_query = "&".join(redacted_q)
    else:
        clean_query = ""

    return urlunsplit((scheme, netloc, clean_path, clean_query, ""))


def _is_local_anvil_rpc_url(rpc_url: str, settings: Optional[Settings] = None) -> bool:
    try:
        parsed = urlsplit(rpc_url.strip())
        host = (parsed.hostname or "").lower()
    except Exception:
        return False
    if host in ("127.0.0.1", "localhost", "0.0.0.0", "::1"):
        return True
    if settings is not None:
        anvil_rpc = _clean_opt_str(getattr(settings, "anvil_web3_rpc_url", None))
        if anvil_rpc and normalize_rpc_endpoint_identity(rpc_url) == normalize_rpc_endpoint_identity(anvil_rpc):
            return True
    return False


def _validate_http_rpc_url(raw_url: str, label: str) -> str:
    cleaned = raw_url.strip()
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"{label} is invalid.")
    try:
        parsed = urlsplit(cleaned)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        _ = parsed.port
    except Exception as exc:
        raise ValueError(f"{label} is malformed.") from exc
    if scheme not in ("http", "https") or not host:
        raise ValueError(f"{label} must be an http(s) URL with a valid host.")
    return cleaned


def resolve_rpc_url_for_chain(chain_id: int, settings: Optional[Settings] = None) -> str:
    """Resolve configured RPC URL for `chain_id` strictly without leaking Anvil URLs into Sepolia."""
    cfg = settings or get_settings()
    cid = int(chain_id)

    if cid == 11155111:
        sep_candidate = _clean_opt_str(getattr(cfg, "sepolia_web3_rpc_url", None))
        gen_candidate = _clean_opt_str(getattr(cfg, "web3_rpc_url", None))

        if sep_candidate is not None:
            validated = _validate_http_rpc_url(sep_candidate, "Sepolia Web3 RPC URL")
            if _is_local_anvil_rpc_url(validated, cfg):
                raise ValueError("Sepolia Web3 RPC URL cannot point to a local Anvil endpoint.")
            return validated

        if gen_candidate is not None:
            validated = _validate_http_rpc_url(gen_candidate, "Web3 RPC URL")
            if _is_local_anvil_rpc_url(validated, cfg):
                raise ValueError(
                    "Sepolia Web3 RPC URL is not configured (cannot use Anvil/localhost RPC URL on Sepolia)."
                )
            return validated

        raise ValueError("Sepolia Web3 RPC URL is not configured. Set SEPOLIA_WEB3_RPC_URL explicitly.")

    if cid == 31337:
        anvil_candidate = _clean_opt_str(getattr(cfg, "anvil_web3_rpc_url", None))
        gen_candidate = _clean_opt_str(getattr(cfg, "web3_rpc_url", None))
        chosen = anvil_candidate if anvil_candidate is not None else gen_candidate
        if chosen is None:
            raise ValueError("Anvil Web3 RPC URL is not configured.")
        return _validate_http_rpc_url(chosen, "Anvil Web3 RPC URL")

    raise ValueError(f"Unsupported chain_id '{chain_id}' for RPC resolution.")


def _collect_secret_replacements(raw_url: str) -> dict[str, str]:
    """Extract literal and partial credential patterns from a configured RPC URL for safe scrubbing."""
    replacements: dict[str, str] = {}
    raw = (raw_url or "").strip()
    if not raw:
        return replacements

    sanitized_full = sanitize_rpc_url(raw)
    replacements[raw] = sanitized_full

    try:
        parsed = urlsplit(raw)
    except Exception:
        return replacements

    scheme_lower = (parsed.scheme or "").lower()
    if scheme_lower in ("http", "https") and parsed.hostname:
        try:
            port = parsed.port
        except Exception:
            port = None
        host_fmt = f"[{parsed.hostname}]" if ":" in parsed.hostname and not parsed.hostname.startswith("[") else parsed.hostname
        host_port = f"{host_fmt}:{port}" if port is not None else host_fmt

        san_parsed = urlsplit(sanitized_full)
        # Host+path+query (without scheme/userinfo) handles partial URLs emitted by HTTP clients
        san_tail = f"{san_parsed.path}{('?' + san_parsed.query) if san_parsed.query else ''}"
        raw_tail = f"{parsed.path}{('?' + parsed.query) if parsed.query else ''}"
        if raw_tail:
            replacements[f"{host_port}{raw_tail}"] = f"{san_parsed.netloc}{san_tail}"
            replacements[f"{host_fmt}{raw_tail}"] = f"{san_parsed.netloc}{san_tail}"
        if parsed.path and san_parsed.path != parsed.path:
            replacements[f"{host_port}{parsed.path}"] = f"{san_parsed.netloc}{san_parsed.path}"
            replacements[f"{host_fmt}{parsed.path}"] = f"{san_parsed.netloc}{san_parsed.path}"
            replacements[parsed.path] = san_parsed.path
            decoded_path = _decode_component_bounded(parsed.path)
            if decoded_path and decoded_path != parsed.path:
                replacements[decoded_path] = san_parsed.path

        # Userinfo credentials
        if parsed.username and parsed.password:
            replacements[f"{parsed.username}:{parsed.password}"] = "[REDACTED]"
            dec_pair = f"{_decode_component_bounded(parsed.username)}:{_decode_component_bounded(parsed.password)}"
            replacements[dec_pair] = "[REDACTED]"
        if parsed.password:
            replacements[parsed.password] = "[REDACTED]"
            dec_pw = _decode_component_bounded(parsed.password)
            if len(dec_pw) >= 3:
                replacements[dec_pw] = "[REDACTED]"
        if parsed.username:
            dec_user = _decode_component_bounded(parsed.username)
            if len(parsed.username) >= 4 and parsed.username.lower() not in (_SAFE_NS_CHILD_SEGMENTS | {"user", "admin"}):
                replacements[parsed.username] = "[REDACTED]"
            if len(dec_user) >= 4 and dec_user.lower() not in (_SAFE_NS_CHILD_SEGMENTS | {"user", "admin"}):
                replacements[dec_user] = "[REDACTED]"

        # Secret path segments (raw and percent-decoded)
        if parsed.path:
            prev_non_empty: Optional[str] = None
            for part in parsed.path.split("/"):
                if not part:
                    continue
                if _is_secret_path_segment(part, prev_non_empty):
                    if len(part) >= 4:
                        replacements[part] = "[REDACTED]"
                    dec_part = _decode_component_bounded(part)
                    if len(dec_part) >= 4:
                        replacements[dec_part] = "[REDACTED]"
                prev_non_empty = part

        # Secret query parameters and values
        if parsed.query:
            for item in parsed.query.split("&"):
                if "=" in item:
                    rk, rv = item.split("=", 1)
                    if _is_secret_query_param(rk, rv):
                        replacements[item] = f"{rk}=[REDACTED]"
                        if len(rv) >= 6:
                            replacements[rv] = "[REDACTED]"
            for k, v in parse_qsl(parsed.query, keep_blank_values=True):
                if _is_secret_query_param(k, v):
                    if v:
                        replacements[f"{k}={v}"] = f"{k}=[REDACTED]"
                    if len(v) >= 6:
                        replacements[v] = "[REDACTED]"

    return {k: v for k, v in replacements.items() if k}


def scrub_rpc_secrets(text: Any, raw_secret_urls: Optional[Any] = None) -> str:
    """
    Defensively redact RPC URLs and embedded credentials from exception messages, logs,
    and diagnostic strings without removing useful non-secret context.

    Scrubs:
      1. Any HTTP(S) URL substrings via `sanitize_rpc_url()`.
      2. Standalone secret query fragments (e.g. `?api_key=...`).
      3. Known exact and partial credentials/URL fragments from supplied or configured RPC URLs.
    """
    if text is None:
        return ""
    scrubbed = str(text)
    if not scrubbed:
        return ""

    # 1. Scrub any full HTTP(S) URLs present in the message
    def _replace_http_url(match: re.Match[str]) -> str:
        token = match.group(0)
        trailing = ""
        while token and token[-1] in ".,;:" or (token.endswith(")") and token.count(")") > token.count("(")):
            trailing = token[-1] + trailing
            token = token[:-1]
        return f"{sanitize_rpc_url(token)}{trailing}"

    scrubbed = _HTTP_URL_IN_TEXT_RE.sub(_replace_http_url, scrubbed)

    # 2. Scrub standalone query-param secret fragments without corrupting already-redacted [REDACTED] values
    def _replace_query_secret(match: re.Match[str]) -> str:
        prefix, value = match.group(1), match.group(2)
        end_idx = match.end()
        if value == "[REDACTED" and scrubbed[end_idx : end_idx + 1] == "]":
            return match.group(0)
        return f"{prefix}[REDACTED]"

    scrubbed = _QUERY_SECRET_IN_TEXT_RE.sub(_replace_query_secret, scrubbed)

    # 3. Collect explicit + configured RPC URL candidates and scrub partial/literal fragments
    candidate_urls: list[str] = []
    if isinstance(raw_secret_urls, str):
        if raw_secret_urls.strip():
            candidate_urls.append(raw_secret_urls.strip())
    elif isinstance(raw_secret_urls, Iterable):
        for item in raw_secret_urls:
            if isinstance(item, str) and item.strip():
                candidate_urls.append(item.strip())

    try:
        cfg = get_settings()
        for attr in ("sepolia_web3_rpc_url", "anvil_web3_rpc_url", "web3_rpc_url"):
            val = _clean_opt_str(getattr(cfg, attr, None))
            if val:
                candidate_urls.append(val)
    except Exception:
        pass

    literal_map: dict[str, str] = {}
    for candidate in candidate_urls:
        literal_map.update(_collect_secret_replacements(candidate))

    for secret_lit in sorted(literal_map.keys(), key=len, reverse=True):
        if secret_lit in scrubbed:
            scrubbed = scrubbed.replace(secret_lit, literal_map[secret_lit])

    return scrubbed


def _scrub_secret_from_text(text: str, raw_secret_url: Optional[str] = None) -> str:
    return scrub_rpc_secrets(text, raw_secret_url)


def get_web3(rpc_url: Optional[str] = None, chain_id: Optional[int] = None) -> Web3:
    """Return a Web3 instance configured for the given RPC URL or chain ID."""
    settings = get_settings()
    if rpc_url is not None and str(rpc_url).strip():
        url = str(rpc_url).strip()
    elif chain_id is not None:
        url = resolve_rpc_url_for_chain(int(chain_id), settings)
    else:
        url = settings.web3_rpc_url
    return Web3(Web3.HTTPProvider(url))


def resolve_abi_path(configured_path: Optional[str | Path] = None) -> Path:
    """
    Resolve the ABI file path reliably regardless of the current working directory.

    Searches:
      1. Exactly as specified (absolute or relative to CWD).
      2. Relative to the repository root (4 directories up from this module).
      3. Relative to the backend directory (3 directories up from this module).
      4. Stripping or prepending '../' or 'contracts/'.
    """
    settings = get_settings()
    path_to_check = configured_path or settings.escrow_abi_path
    path = Path(path_to_check)
    if path.exists():
        return path.resolve()

    # Module is at: <repo_root>/backend/app/core/blockchain.py
    core_dir = Path(__file__).resolve().parent
    app_dir = core_dir.parent
    backend_dir = app_dir.parent
    repo_root = backend_dir.parent

    candidates = [
        repo_root / path,
        backend_dir / path,
        repo_root / "contracts" / "out" / "CipherTradeEscrow.sol" / "CipherTradeEscrow.json",
        backend_dir.parent / "contracts" / "out" / "CipherTradeEscrow.sol" / "CipherTradeEscrow.json",
    ]

    clean_name = path.name
    if clean_name:
        candidates.append(repo_root / "contracts" / "out" / "CipherTradeEscrow.sol" / clean_name)

    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()

    # Fallback to original path if not found
    return path


def load_v2_contract_abi(configured_path: Optional[str | Path] = None) -> Optional[List[dict]]:
    """Load and validate CipherTradeEscrowV2 ABI against V2 contract signatures."""
    default_rel = "contracts/out/CipherTradeEscrowV2.sol/CipherTradeEscrowV2.json"
    return _load_validated_contract_abi(
        configured_path or default_rel,
        default_relative=default_rel,
        label="CipherTradeEscrowV2 ABI",
        expected_contract="v2",
    )


def resolve_strict_abi_path(
    configured_path: Optional[str | Path],
    *,
    default_relative: Optional[str] = None,
) -> Optional[Path]:
    """
    Resolve an explicit ABI file path without substituting unrelated default artifacts
    when a custom path does not exist.
    """
    if configured_path is None:
        return None
    raw_str = str(configured_path).strip()
    if not raw_str:
        return None

    path = Path(raw_str)
    core_dir = Path(__file__).resolve().parent
    backend_dir = core_dir.parent.parent
    repo_root = backend_dir.parent

    if path.is_absolute():
        return path.resolve() if path.is_file() else None

    candidates: list[Path] = [path, repo_root / path, backend_dir / path]
    if default_relative:
        norm_raw = raw_str.replace("\\", "/").lstrip("./")
        norm_def = default_relative.replace("\\", "/").lstrip("./")
        if norm_raw in (norm_def, f"../{norm_def}"):
            candidates.append(repo_root / norm_def)
            candidates.append(backend_dir / norm_def)

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


_REQUIRED_ABI_SIGNATURES: dict[str, tuple[frozenset[tuple[str, int]], frozenset[tuple[str, int]]]] = {
    "v1": (
        frozenset({("fundDeal", 3), ("confirmDelivery", 1), ("withdrawPayment", 1), ("getDeal", 1)}),
        frozenset({("DealFunded", 6)}),
    ),
    "v2": (
        frozenset(
            {
                ("fundDealWithConsent", 3),
                ("hashBuyerConsent", 2),
                ("hashSellerConsent", 2),
                ("isConsentNonceUsed", 1),
                ("isDealUuidFunded", 1),
                ("confirmDelivery", 1),
                ("withdrawPayment", 1),
                ("getDeal", 1),
            }
        ),
        frozenset({("DealFunded", 9)}),
    ),
    "v3": (
        frozenset(
            {
                ("treasury", 0),
                ("feeBps", 0),
                ("isTokenAllowed", 1),
                ("fundDealWithConsent", 3),
                ("fundRegisteredDeal", 1),
                ("getAuthorizedAgreement", 1),
                ("registerInitialAgreement", 3),
                ("getDeal", 1),
            }
        ),
        frozenset(
            {
                ("DealFunded", 11),
                ("InitialAgreementRegistered", 7),
                ("AgreementAmended", 7),
                ("DeliveryDeadlineExtended", 3),
            }
        ),
    ),
}


def validate_abi_entries(
    abi: Any,
    label: str,
    *,
    expected_contract: Optional[str] = None,
) -> None:
    """Validate structural well-formedness and optional contract signature identity for an ABI list."""
    if not isinstance(abi, list) or len(abi) == 0:
        raise ValueError(f"{label} JSON artifact does not contain a valid non-empty 'abi' list.")

    functions: set[tuple[str, int]] = set()
    events: set[tuple[str, int]] = set()
    for entry in abi:
        if not isinstance(entry, dict):
            raise ValueError(f"{label} contains malformed non-object ABI entries.")
        entry_type = entry.get("type")
        if not isinstance(entry_type, str) or not entry_type.strip():
            raise ValueError(f"{label} contains an ABI entry missing a valid 'type'.")
        if entry_type in ("function", "event"):
            name = entry.get("name")
            inputs = entry.get("inputs")
            if not isinstance(name, str) or not name.strip() or not isinstance(inputs, list):
                raise ValueError(f"{label} contains a malformed {entry_type} ABI entry.")
            sig = (name, len(inputs))
            if entry_type == "function":
                functions.add(sig)
            else:
                events.add(sig)

    if expected_contract is not None:
        contract_key = expected_contract.strip().lower()
        if contract_key not in _REQUIRED_ABI_SIGNATURES:
            raise ValueError(f"Unsupported ABI identity policy '{expected_contract}'.")
        req_fns, req_evs = _REQUIRED_ABI_SIGNATURES[contract_key]
        missing_fns = sorted(f"{n}/{k}" for (n, k) in (req_fns - functions))
        missing_evs = sorted(f"{n}/{k}" for (n, k) in (req_evs - events))
        if missing_fns or missing_evs:
            parts: list[str] = []
            if missing_fns:
                parts.append(f"functions={','.join(missing_fns)}")
            if missing_evs:
                parts.append(f"events={','.join(missing_evs)}")
            raise ValueError(
                f"{label} does not match required {contract_key.upper()} contract ABI signatures ({'; '.join(parts)})."
            )


def validate_abi_file(
    configured_path: Optional[str | Path],
    label: str,
    *,
    default_relative: Optional[str] = None,
    expected_contract: Optional[str] = None,
) -> Path:
    """Validate that an ABI artifact path exists, parses cleanly, and matches contract identity."""
    if configured_path is None or not str(configured_path).strip():
        raise ValueError(f"{label} must be configured.")
    resolved = resolve_strict_abi_path(configured_path, default_relative=default_relative)
    if resolved is None:
        raise ValueError(f"{label} artifact file was not found.")
    try:
        with resolved.open("r", encoding="utf-8") as f:
            artifact = json.load(f)
    except Exception as exc:
        raise ValueError(f"{label} contains unreadable or malformed JSON.") from exc
    abi = artifact.get("abi") if isinstance(artifact, dict) else None
    validate_abi_entries(abi, label, expected_contract=expected_contract)
    return resolved


def _load_validated_contract_abi(
    configured_path: Optional[str | Path],
    *,
    default_relative: str,
    label: str,
    expected_contract: str,
) -> Optional[List[dict]]:
    """Resolve an ABI artifact without wrong-contract fallback and validate its contract identity."""
    resolved = resolve_strict_abi_path(configured_path, default_relative=default_relative)
    if resolved is None:
        logger.warning("%s artifact file not found for configured path %s", label, configured_path)
        return None
    try:
        with resolved.open("r", encoding="utf-8") as f:
            artifact = json.load(f)
        abi = artifact.get("abi") if isinstance(artifact, dict) else None
        validate_abi_entries(abi, label, expected_contract=expected_contract)
        return abi
    except Exception as exc:
        logger.error("Failed to parse valid %s from %s: %s", label, resolved, exc)
        return None


def load_v3_contract_abi(configured_path: Optional[str | Path] = None) -> Optional[List[dict]]:
    """Load CipherTradeEscrowV3 ABI from the configured or compiled Foundry artifact."""
    default_rel = "contracts/out/CipherTradeEscrowV3.sol/CipherTradeEscrowV3.json"
    raw_path: Optional[str | Path] = configured_path
    if raw_path is None:
        try:
            raw_path = getattr(get_settings(), "escrow_v3_contract_abi_path", None) or default_rel
        except Exception:
            raw_path = default_rel
    return _load_validated_contract_abi(
        raw_path,
        default_relative=default_rel,
        label="CipherTradeEscrowV3 ABI",
        expected_contract="v3",
    )


def validate_sepolia_v3_contract_address(
    raw_address: Any,
    settings: Optional[Settings] = None,
) -> str:
    """
    Validate and checksum a Sepolia (11155111) CipherTradeEscrowV3 address, rejecting
    missing/zero addresses, known Anvil defaults (V1/V2/V3), and any configured
    Anvil deployment address collision.
    """
    if not raw_address or not str(raw_address).strip() or not Web3.is_address(str(raw_address).strip()):
        raise ValueError(
            "CipherTradeEscrowV3 address is not configured or invalid for chain_id 11155111"
        )
    checksummed = Web3.to_checksum_address(str(raw_address).strip())
    if checksummed == ZERO_ADDRESS:
        raise ValueError(
            "CipherTradeEscrowV3 address cannot be the zero address for chain_id 11155111"
        )

    forbidden_anvil: set[str] = {
        ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
    }
    cfg = settings or get_settings()
    for attr in (
        "anvil_escrow_contract_address",
        "anvil_escrow_v2_contract_address",
        "anvil_escrow_v3_contract_address",
    ):
        anvil_val = _clean_opt_str(getattr(cfg, attr, None))
        if anvil_val and Web3.is_address(anvil_val):
            anvil_chk = Web3.to_checksum_address(anvil_val)
            if anvil_chk != ZERO_ADDRESS:
                forbidden_anvil.add(anvil_chk)

    if checksummed in forbidden_anvil:
        raise ValueError(
            "Sepolia CipherTradeEscrowV3 address cannot reference a known or configured Anvil deployment address."
        )
    return checksummed


def get_escrow_v3_contract(
    w3: Optional[Web3] = None,
    address: Optional[str] = None,
    abi: Optional[List[dict]] = None,
    chain_id: Optional[int] = None,
) -> Optional[Contract]:
    """
    Return a web3.eth.contract instance for CipherTradeEscrowV3.

    When `address` is omitted, resolves strictly by `chain_id` (or `settings.chain_id`)
    so Sepolia (`11155111`) never falls back to Anvil (`31337`) addresses.
    """
    settings = get_settings()
    resolved_chain_id = int(chain_id if chain_id is not None else settings.chain_id)
    if address:
        contract_addr = address
    else:
        if resolved_chain_id == 11155111:
            contract_addr = _clean_opt_str(settings.sepolia_escrow_v3_contract_address)
        elif resolved_chain_id == 31337:
            contract_addr = _clean_opt_str(settings.escrow_v3_contract_address) or _clean_opt_str(
                settings.anvil_escrow_v3_contract_address
            )
        else:
            contract_addr = None

    if not contract_addr:
        return None
    if resolved_chain_id == 11155111:
        checksummed = validate_sepolia_v3_contract_address(contract_addr, settings)
    else:
        checksummed = Web3.to_checksum_address(contract_addr)
    contract_abi = abi or load_v3_contract_abi()
    if not contract_abi:
        return None
    client = w3 or get_web3(chain_id=resolved_chain_id)
    return client.eth.contract(address=checksummed, abi=contract_abi)


def _clean_opt_str(val: Any) -> Optional[str]:
    """Treat None or empty/whitespace-only strings deliberately as unset (None)."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def resolve_v1_contract_address(
    chain_id: int,
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """
    Resolve legacy CipherTradeEscrow (V1) contract address safely by chain ID.

    - On Anvil (31337): uses `escrow_contract_address` if configured, or `anvil_escrow_contract_address`.
    - On Sepolia (11155111): never exposes Anvil default V1 address (`0x5FbDB...`); uses explicit
      `sepolia_escrow_contract_address` (or non-Anvil generic `escrow_contract_address`) and returns
      None when Sepolia V1 is unconfigured or only local Anvil V1 is present.
    """
    cfg = settings or get_settings()
    cid = int(chain_id)
    generic = _clean_opt_str(getattr(cfg, "escrow_contract_address", None))

    if cid == 31337:
        raw = generic if generic is not None else _clean_opt_str(getattr(cfg, "anvil_escrow_contract_address", None))
        if raw is None:
            return None
        if not Web3.is_address(raw):
            raise ValueError(f"Invalid Anvil V1 contract address: '{raw}'.")
        chk = Web3.to_checksum_address(raw)
        return None if chk == ZERO_ADDRESS else chk

    if cid == 11155111:
        sep = _clean_opt_str(getattr(cfg, "sepolia_escrow_contract_address", None))
        sep_chk: Optional[str] = None
        if sep is not None:
            if not Web3.is_address(sep):
                raise ValueError(f"Invalid Sepolia V1 contract address: '{sep}'.")
            sep_chk = Web3.to_checksum_address(sep)
            if sep_chk == ZERO_ADDRESS:
                raise ValueError("Sepolia V1 contract address cannot be the zero address.")
            if sep_chk == ANVIL_DEFAULT_V1_CONTRACT_ADDRESS:
                raise ValueError("Sepolia V1 contract address cannot use the local Anvil V1 default address.")

        gen_chk: Optional[str] = None
        if generic is not None:
            if not Web3.is_address(generic):
                raise ValueError(f"Invalid V1 contract address: '{generic}'.")
            candidate = Web3.to_checksum_address(generic)
            if candidate == ZERO_ADDRESS:
                raise ValueError("V1 contract address cannot be the zero address.")
            # A generic Anvil V1 address in shared .env must never be exposed on Sepolia
            if candidate != ANVIL_DEFAULT_V1_CONTRACT_ADDRESS:
                gen_chk = candidate

        if sep_chk is not None and gen_chk is not None and sep_chk != gen_chk:
            raise ValueError(
                f"Conflicting Sepolia V1 contract addresses configured: "
                f"SEPOLIA_ESCROW_CONTRACT_ADDRESS ({sep_chk}) != ESCROW_CONTRACT_ADDRESS ({gen_chk})."
            )
        return sep_chk if sep_chk is not None else gen_chk

    raise ValueError(f"Unsupported chain_id '{chain_id}' for V1 contract resolution.")


def resolve_v2_contract_address(
    chain_id: int,
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """
    Resolve CipherTradeEscrowV2 contract address safely by chain ID.
    Never leaks local Anvil V2 defaults into Sepolia (11155111).
    """
    cfg = settings or get_settings()
    cid = int(chain_id)
    generic = _clean_opt_str(getattr(cfg, "escrow_v2_contract_address", None))

    if cid == 31337:
        raw = generic if generic is not None else _clean_opt_str(getattr(cfg, "anvil_escrow_v2_contract_address", None))
        if raw is None:
            return None
        if not Web3.is_address(raw):
            raise ValueError(f"Invalid Anvil V2 contract address: '{raw}'.")
        chk = Web3.to_checksum_address(raw)
        return None if chk == ZERO_ADDRESS else chk

    if cid == 11155111:
        sep = _clean_opt_str(getattr(cfg, "sepolia_escrow_v2_contract_address", None))
        sep_chk: Optional[str] = None
        if sep is not None:
            if not Web3.is_address(sep):
                raise ValueError(f"Invalid Sepolia V2 contract address: '{sep}'.")
            sep_chk = Web3.to_checksum_address(sep)
            if sep_chk == ZERO_ADDRESS:
                raise ValueError("Sepolia V2 contract address cannot be the zero address.")
            if sep_chk == ANVIL_DEFAULT_V2_CONTRACT_ADDRESS:
                raise ValueError("Sepolia V2 contract address cannot use the local Anvil V2 default address.")

        gen_chk: Optional[str] = None
        if generic is not None:
            if not Web3.is_address(generic):
                raise ValueError(f"Invalid V2 contract address: '{generic}'.")
            candidate = Web3.to_checksum_address(generic)
            if candidate == ZERO_ADDRESS:
                raise ValueError("V2 contract address cannot be the zero address.")
            if candidate != ANVIL_DEFAULT_V2_CONTRACT_ADDRESS:
                gen_chk = candidate

        if sep_chk is not None and gen_chk is not None and sep_chk != gen_chk:
            raise ValueError(
                f"Conflicting Sepolia V2 contract addresses configured: "
                f"SEPOLIA_ESCROW_V2_CONTRACT_ADDRESS ({sep_chk}) != ESCROW_V2_CONTRACT_ADDRESS ({gen_chk})."
            )
        return sep_chk if sep_chk is not None else gen_chk

    raise ValueError(f"Unsupported chain_id '{chain_id}' for V2 contract resolution.")


def _validate_sepolia_treasury_candidate(raw: str, label: str) -> str:
    if not Web3.is_address(raw):
        raise ValueError(f"Invalid {label}: '{raw}'.")
    checksummed = Web3.to_checksum_address(raw)
    if checksummed == ZERO_ADDRESS:
        raise ValueError(f"{label} cannot be the zero address.")
    if checksummed == ANVIL_DEFAULT_TREASURY_ADDRESS:
        raise ValueError(
            f"{label} cannot use the local Anvil default treasury address."
        )
    return checksummed


def resolve_v3_treasury_address(chain_id: int, settings: Optional[Settings] = None) -> str:
    """
    Resolve and validate the configured V3 treasury address for `chain_id`.

    Deterministic Sepolia (11155111) policy:
      1. Explicitly blank/whitespace SEPOLIA_TREASURY_ADDRESS or TREASURY_ADDRESS is treated as unset.
      2. If both SEPOLIA_TREASURY_ADDRESS and TREASURY_ADDRESS are set and valid, they must match;
         conflicting addresses are rejected rather than silently picking one.
      3. When SEPOLIA_TREASURY_ADDRESS is unset/blank, explicit non-Anvil TREASURY_ADDRESS is permitted
         as an explicit generic fallback.
      4. ANVIL_TREASURY_ADDRESS is never used on Sepolia and Anvil default account #4 is rejected.
    On Anvil (31337):
      - Uses explicit non-blank `treasury_address`, or falls back to scoped `anvil_treasury_address`.
    """
    cfg = settings or get_settings()
    cid = int(chain_id)

    if cid == 11155111:
        sep = _clean_opt_str(getattr(cfg, "sepolia_treasury_address", None))
        gen = _clean_opt_str(getattr(cfg, "treasury_address", None))

        sep_chk = (
            _validate_sepolia_treasury_candidate(sep, "Sepolia treasury address")
            if sep is not None
            else None
        )
        gen_chk = (
            _validate_sepolia_treasury_candidate(gen, "Sepolia treasury address")
            if gen is not None
            else None
        )

        if sep_chk is not None and gen_chk is not None:
            if sep_chk != gen_chk:
                raise ValueError(
                    f"Conflicting Sepolia treasury configuration: SEPOLIA_TREASURY_ADDRESS ({sep_chk}) "
                    f"does not match TREASURY_ADDRESS ({gen_chk})."
                )
            return sep_chk
        if sep_chk is not None:
            return sep_chk
        if gen_chk is not None:
            return gen_chk

        raise ValueError(
            "Sepolia treasury address is not configured. "
            "Set SEPOLIA_TREASURY_ADDRESS or TREASURY_ADDRESS explicitly."
        )

    if cid == 31337:
        gen = _clean_opt_str(getattr(cfg, "treasury_address", None))
        raw = gen if gen is not None else _clean_opt_str(getattr(cfg, "anvil_treasury_address", None))
        if raw is None:
            raise ValueError("Anvil treasury address is not configured.")
        if not Web3.is_address(raw):
            raise ValueError(f"Invalid Anvil treasury address: '{raw}'.")
        checksummed = Web3.to_checksum_address(raw)
        if checksummed == ZERO_ADDRESS:
            raise ValueError("Treasury address cannot be the zero address.")
        return checksummed

    raise ValueError(f"Unsupported chain_id '{chain_id}' for V3 treasury resolution.")


def resolve_v3_platform_fee_bps(settings: Optional[Settings] = None) -> int:
    """Resolve and validate configured V3 platform fee in basis points (0..500)."""
    cfg = settings or get_settings()
    raw_fee = getattr(cfg, "platform_fee_bps", None)
    if raw_fee is None:
        raise ValueError("PLATFORM_FEE_BPS is not configured.")
    fee_bps = int(raw_fee)
    if fee_bps < 0 or fee_bps > MAX_V3_FEE_BPS:
        raise ValueError(
            f"Invalid platform_fee_bps '{fee_bps}': must be between 0 and {MAX_V3_FEE_BPS}."
        )
    return fee_bps


def verify_v3_onchain_treasury_and_fee_parity(
    *,
    chain_id: int,
    v3_contract_address: str,
    expected_treasury: str,
    expected_fee_bps: int,
    w3: Optional[Web3] = None,
    ttl_seconds: Optional[int] = None,
) -> Tuple[str, int]:
    """
    Verify on-chain that deployed `V3.treasury()` and `V3.feeBps()` exactly match
    the expected backend configuration before creating or consenting to an agreement.

    Threat-model policy:
      - `CipherTradeEscrowV3.treasury` and `feeBps` are owner-mutable on-chain, so Sepolia
        defaults to `sepolia_parity_cache_ttl_seconds = 0` (always performs a live read).
      - When an explicit positive `ttl_seconds` (or non-Sepolia TTL) is configured, entries are
        keyed by `(chain_id, normalized_rpc_endpoint_hash, v3_contract, expected_treasury, expected_fee)`,
        checked with `time.monotonic()`, protected per key by a lock against check/use races,
        bypassed for caller-supplied `w3`, and evicted immediately on any failure.
    """
    cfg = get_settings()
    cid = int(chain_id)

    if not v3_contract_address or not Web3.is_address(v3_contract_address):
        raise ValueError(f"Invalid or missing V3 contract address for chain {cid}.")
    v3_chk = Web3.to_checksum_address(v3_contract_address)
    if v3_chk == ZERO_ADDRESS:
        raise ValueError(f"V3 contract address cannot be zero address for chain {cid}.")

    if not expected_treasury or not Web3.is_address(expected_treasury):
        raise ValueError("Invalid expected treasury address for V3 parity check.")
    exp_treasury_chk = Web3.to_checksum_address(expected_treasury)
    if exp_treasury_chk == ZERO_ADDRESS:
        raise ValueError("Expected treasury address cannot be zero address.")

    exp_fee = int(expected_fee_bps)
    if exp_fee < 0 or exp_fee > MAX_V3_FEE_BPS:
        raise ValueError(f"Expected fee_bps '{exp_fee}' exceeds maximum {MAX_V3_FEE_BPS}.")

    if w3 is None:
        rpc_url = resolve_rpc_url_for_chain(cid, cfg)
        endpoint_id = normalize_rpc_endpoint_identity(rpc_url)
    else:
        rpc_url = ""
        endpoint_id = "__caller_w3__"

    if ttl_seconds is not None:
        effective_ttl = max(0, int(ttl_seconds))
    elif cid == 11155111:
        effective_ttl = max(0, int(getattr(cfg, "sepolia_parity_cache_ttl_seconds", 0)))
    else:
        effective_ttl = max(0, int(getattr(cfg, "token_verification_ttl_seconds", 300)))

    cache_key = (cid, endpoint_id, v3_chk, exp_treasury_chk, exp_fee)
    key_lock = _get_parity_key_lock(cache_key)

    def _evict_key() -> None:
        with _v3_parity_cache_lock:
            _v3_parity_cache.pop(cache_key, None)

    with key_lock:
        if w3 is None and effective_ttl > 0:
            with _v3_parity_cache_lock:
                entry = _v3_parity_cache.get(cache_key)
                if entry is not None:
                    cached_treasury, cached_fee, checked_at = entry
                    if (time.monotonic() - checked_at) < effective_ttl:
                        return cached_treasury, cached_fee
                    _v3_parity_cache.pop(cache_key, None)

        contract_abi = load_v3_contract_abi()
        if not contract_abi:
            _evict_key()
            raise ValueError("CipherTradeEscrowV3 ABI artifact is unavailable; cannot verify contract parity.")

        try:
            if w3 is not None:
                client = w3
            elif rpc_url == str(getattr(cfg, "web3_rpc_url", "") or "").strip():
                client = get_web3()
            else:
                client = get_web3(rpc_url=rpc_url)
        except Exception as exc:
            _evict_key()
            raise ValueError(
                f"Failed to initialize RPC client for V3 contract parity check: {_scrub_secret_from_text(str(exc), rpc_url)}"
            ) from exc

        try:
            if not client or not client.is_connected():
                _evict_key()
                raise ValueError("Blockchain RPC provider is not connected for V3 contract parity check.")
            rpc_chain_id = int(client.eth.chain_id)
        except ValueError:
            _evict_key()
            raise
        except Exception as exc:
            _evict_key()
            raise ValueError(
                f"Failed to query RPC chain ID for V3 contract parity check: {_scrub_secret_from_text(str(exc), rpc_url)}"
            ) from exc

        if rpc_chain_id != cid:
            _evict_key()
            raise ValueError(
                f"Connected RPC chain ID ({rpc_chain_id}) does not match expected chain ID ({cid})."
            )

        try:
            code = client.eth.get_code(v3_chk)
        except Exception as exc:
            _evict_key()
            raise ValueError(
                f"Failed to query bytecode at V3 contract {v3_chk}: {_scrub_secret_from_text(str(exc), rpc_url)}"
            ) from exc

        if (
            code is None
            or code in (b"", b"\x00")
            or (isinstance(code, (bytes, bytearray)) and len(code) == 0)
            or (isinstance(code, str) and code.lower() in ("0x", "0x0", ""))
        ):
            _evict_key()
            raise ValueError(f"CipherTradeEscrowV3 at {v3_chk} has no deployed bytecode on chain {cid}.")

        contract = get_escrow_v3_contract(w3=client, address=v3_chk, abi=contract_abi, chain_id=cid)
        if contract is None:
            _evict_key()
            raise ValueError(f"Unable to instantiate CipherTradeEscrowV3 contract at {v3_chk}.")

        try:
            raw_oc_treasury = contract.functions.treasury().call()
            raw_oc_fee = contract.functions.feeBps().call()
        except Exception as exc:
            _evict_key()
            raise ValueError(
                f"Failed to read on-chain treasury() / feeBps() from V3 contract {v3_chk}: "
                f"{_scrub_secret_from_text(str(exc), rpc_url)}"
            ) from exc

        if not raw_oc_treasury or not Web3.is_address(str(raw_oc_treasury)):
            _evict_key()
            raise ValueError(
                f"On-chain V3 contract at {v3_chk} returned invalid treasury address '{raw_oc_treasury}'."
            )

        oc_treasury = Web3.to_checksum_address(str(raw_oc_treasury))
        if oc_treasury == ZERO_ADDRESS:
            _evict_key()
            raise ValueError(f"On-chain V3 contract at {v3_chk} returned zero treasury address.")

        oc_fee = int(raw_oc_fee)
        if oc_treasury != exp_treasury_chk:
            _evict_key()
            raise ValueError(
                f"Treasury configuration mismatch on chain {cid}: backend expects {exp_treasury_chk}, "
                f"deployed V3 contract treasury() is {oc_treasury}."
            )
        if oc_fee != exp_fee:
            _evict_key()
            raise ValueError(
                f"Platform fee configuration mismatch on chain {cid}: backend expects {exp_fee} bps, "
                f"deployed V3 contract feeBps() is {oc_fee} bps."
            )

        if w3 is None and effective_ttl > 0:
            with _v3_parity_cache_lock:
                _v3_parity_cache[cache_key] = (oc_treasury, oc_fee, time.monotonic())
        return oc_treasury, oc_fee


def get_escrow_v2_contract(
    w3: Optional[Web3] = None,
    address: Optional[str] = None,
    abi: Optional[List[dict]] = None,
    chain_id: Optional[int] = None,
) -> Optional[Contract]:
    """Return a web3.eth.contract instance for CipherTradeEscrowV2."""
    settings = get_settings()
    resolved_chain_id = int(chain_id if chain_id is not None else settings.chain_id)
    contract_addr = address or resolve_v2_contract_address(resolved_chain_id, settings)
    if not contract_addr:
        return None
    contract_abi = abi or load_v2_contract_abi()
    if not contract_abi:
        return None
    client = w3 or get_web3(chain_id=resolved_chain_id)
    checksummed = Web3.to_checksum_address(contract_addr)
    return client.eth.contract(address=checksummed, abi=contract_abi)


def load_contract_abi(configured_path: Optional[str | Path] = None) -> Optional[List[dict]]:
    """
    Load and validate the CipherTradeEscrow (V1) ABI from the configured or compiled Foundry artifact.

    Returns None if the artifact does not exist, fails JSON parsing, or fails V1 signature validation.
    """
    default_rel = "contracts/out/CipherTradeEscrow.sol/CipherTradeEscrow.json"
    raw_path: Optional[str | Path] = configured_path
    if raw_path is None:
        try:
            raw_path = getattr(get_settings(), "escrow_contract_abi_path", None) or default_rel
        except Exception:
            raw_path = default_rel
    return _load_validated_contract_abi(
        raw_path,
        default_relative=default_rel,
        label="CipherTradeEscrow ABI",
        expected_contract="v1",
    )


def get_escrow_contract(
    w3: Optional[Web3] = None,
    address: Optional[str] = None,
    abi: Optional[List[dict]] = None,
    chain_id: Optional[int] = None,
) -> Optional[Contract]:
    """
    Return a web3.eth.contract instance for CipherTradeEscrow.

    Returns None if no contract address is configured or ABI cannot be loaded.
    """
    settings = get_settings()
    resolved_chain_id = int(chain_id if chain_id is not None else settings.chain_id)
    contract_addr = address or resolve_v1_contract_address(resolved_chain_id, settings)
    if not contract_addr:
        return None

    contract_abi = abi or load_contract_abi()
    if not contract_abi:
        return None

    client = w3 or get_web3(chain_id=resolved_chain_id)
    checksummed = Web3.to_checksum_address(contract_addr)
    return client.eth.contract(address=checksummed, abi=contract_abi)


def check_blockchain_health() -> dict:
    """Check connectivity to RPC node and verify chain ID (with sanitized RPC exposure)."""
    settings = get_settings()
    resolved_chain_id = int(settings.chain_id)
    raw_rpc_url = resolve_rpc_url_for_chain(resolved_chain_id, settings)
    default_rpc = str(getattr(settings, "web3_rpc_url", "") or "").strip()
    w3 = get_web3() if raw_rpc_url == default_rpc else get_web3(rpc_url=raw_rpc_url)
    connected = False
    try:
        connected = bool(w3.is_connected())
    except Exception as exc:
        logger.warning("Error connecting to RPC node: %s", _scrub_secret_from_text(str(exc), raw_rpc_url))
    chain_id = None
    chain_id_matches = False

    if connected:
        try:
            chain_id = w3.eth.chain_id
            chain_id_matches = (chain_id == resolved_chain_id)
        except Exception as exc:
            logger.warning("Error querying chain ID: %s", _scrub_secret_from_text(str(exc), raw_rpc_url))

    v1_addr: Optional[str] = None
    try:
        v1_addr = resolve_v1_contract_address(resolved_chain_id, settings)
    except Exception:
        v1_addr = None

    return {
        "connected": connected,
        "rpc_url": sanitize_rpc_url(raw_rpc_url),
        "chain_id": chain_id,
        "expected_chain_id": resolved_chain_id,
        "chain_id_matches": chain_id_matches,
        "contract_configured": bool(v1_addr),
        "contract_address": v1_addr,
    }
