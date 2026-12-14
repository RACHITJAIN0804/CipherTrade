from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re
from typing import Any, List
import unicodedata
from urllib.parse import unquote, urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


ALLOWED_ENVIRONMENTS = frozenset({"development", "dev", "test", "testing", "staging", "production", "prod"})
PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod"})
STAGING_ENVIRONMENTS = frozenset({"staging"})
NETWORKED_DEPLOYMENT_ENVIRONMENTS = frozenset({"staging", "production", "prod"})
MIN_PRODUCTION_DB_PASSWORD_LENGTH = 12


@dataclass(frozen=True)
class EnvironmentSecurityPolicy:
    """Explicit security policy per runtime environment classification."""

    name: str
    requires_strict_validation: bool
    is_production: bool
    is_staging: bool
    allows_local_defaults: bool


def get_environment_security_policy(raw_environment: Any) -> EnvironmentSecurityPolicy:
    raw = (raw_environment or "").strip().lower() if isinstance(raw_environment, str) else ""
    if raw not in ALLOWED_ENVIRONMENTS:
        allowed = ", ".join(sorted(ALLOWED_ENVIRONMENTS))
        raise ProductionConfigurationError(
            f"Invalid ENVIRONMENT value. Expected one of: {allowed}."
        )
    is_prod = raw in PRODUCTION_ENVIRONMENTS
    is_stg = raw in STAGING_ENVIRONMENTS
    strict = raw in NETWORKED_DEPLOYMENT_ENVIRONMENTS
    return EnvironmentSecurityPolicy(
        name=raw,
        requires_strict_validation=strict,
        is_production=is_prod,
        is_staging=is_stg,
        allows_local_defaults=not strict,
    )

_SECRET_PLACEHOLDER_MARKERS = (
    "CHANGE_ME",
    "REPLACE_ME",
    "YOUR_SECRET",
    "DEFAULT_SECRET",
    "DEV_SECRET",
    "TEST_SECRET",
    "DUMMY_SECRET",
    "PLACEHOLDER",
    "EXAMPLE",
    "SECRET_KEY",
    "PASSWORD",
    "CIPHERTRADE",
)
_EXACT_WEAK_SECRETS = frozenset(
    {
        "secret",
        "changeme",
        "password",
        "test",
        "dev",
        "development",
        "production",
        "prod",
        "admin",
        "default",
        "123456",
        "abcdef",
    }
)
_DB_PLACEHOLDER_MARKERS = (
    "CHANGE_ME",
    "REPLACE_ME",
    "YOUR_PASSWORD",
    "PLACEHOLDER",
    "EXAMPLE",
)
_DB_WEAK_PASSWORDS = frozenset({"password", "pass", "pwd", "secret", "ciphertrade", "postgres", "admin", "123456"})
_RPC_PLACEHOLDER_MARKERS = ("CHANGE_ME", "YOUR_API_KEY", "YOUR_KEY", "INFURA_KEY", "ALCHEMY_KEY", "<")
_LOCAL_OR_TEST_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "test", "testserver"})
_DEFAULT_DEV_DATABASE_URLS = frozenset(
    {
        "postgresql+asyncpg://user:password@localhost:5432/ciphertrade",
        "postgresql+asyncpg://ciphertrade:CHANGE_ME@localhost:5432/ciphertrade",
    }
)


class ProductionConfigurationError(ValueError):
    """Raised when application startup detects insecure or invalid configuration for production."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    # Runtime
    environment: str = "development"
    debug: bool = False
    log_level: str = "INFO"

    # Database
    database_url: str = "postgresql+asyncpg://user:password@localhost:5432/ciphertrade"

    # Auth
    secret_key: str = "CHANGE_ME_IN_PRODUCTION"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7

    # CORS
    cors_origins: List[str] = ["http://localhost:5173"]

    # Blockchain (Phase 5 & Phase 6)
    # Generic overrides intentionally default to None so non-local chains fail closed
    # instead of silently inheriting local Anvil addresses.
    escrow_contract_address: str | None = None
    escrow_v2_contract_address: str | None = None
    escrow_v3_contract_address: str | None = None
    escrow_contract_abi_path: str = "contracts/out/CipherTradeEscrow.sol/CipherTradeEscrow.json"
    escrow_v3_contract_abi_path: str = "contracts/out/CipherTradeEscrowV3.sol/CipherTradeEscrowV3.json"
    web3_rpc_url: str = "http://127.0.0.1:8545"
    chain_id: int = 31337

    # Chain-Specific Multi-Token & Contract Addresses (Phase 6.2.2.3)
    # Verification TTL for on-chain token checks (seconds)
    token_verification_ttl_seconds: int = 300
    # Security-sensitive Sepolia V3 treasury/feeBps parity check TTL (0 = always verify fresh on-chain)
    sepolia_parity_cache_ttl_seconds: int = 0

    # Anvil (31337)
    anvil_web3_rpc_url: str | None = None
    anvil_escrow_contract_address: str | None = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
    anvil_escrow_v2_contract_address: str | None = None
    anvil_escrow_v3_contract_address: str | None = None
    anvil_usdc_contract_address: str | None = None
    anvil_usdt_contract_address: str | None = None
    # Sepolia (11155111)
    sepolia_web3_rpc_url: str | None = None
    sepolia_escrow_contract_address: str | None = None
    sepolia_escrow_v2_contract_address: str | None = None
    sepolia_escrow_v3_contract_address: str | None = None
    sepolia_usdc_contract_address: str | None = None
    sepolia_usdt_contract_address: str | None = None

    # Fee & Treasury (Phase 6 V3)
    # Deterministic Sepolia (11155111) policy:
    #   1. SEPOLIA_TREASURY_ADDRESS (explicitly blank/whitespace treated as unset).
    #   2. Explicit non-Anvil TREASURY_ADDRESS fallback when SEPOLIA_TREASURY_ADDRESS is unset/blank.
    #   3. Conflicting non-blank SEPOLIA_TREASURY_ADDRESS and TREASURY_ADDRESS values are rejected.
    #   4. ANVIL_TREASURY_ADDRESS is strictly scoped to local Anvil (31337) and rejected on Sepolia.
    treasury_address: str | None = None
    anvil_treasury_address: str | None = "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65"
    sepolia_treasury_address: str | None = None
    platform_fee_bps: int = 250

    # SIWE (EIP-4361)
    siwe_domain: str = "localhost"
    siwe_uri: str = "http://localhost:5173"
    siwe_expire_minutes: int = 5
    siwe_trusted_domains: list[str] = ["localhost", "127.0.0.1", "testserver", "test"]
    siwe_trusted_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://testserver",
        "http://test",
    ]

    @property
    def escrow_abi_path(self) -> str:
        return self.escrow_contract_abi_path

    @property
    def security_policy(self) -> EnvironmentSecurityPolicy:
        return get_environment_security_policy(self.environment)

    @property
    def normalized_environment(self) -> str:
        return self.security_policy.name

    @property
    def is_staging(self) -> bool:
        return self.security_policy.is_staging

    @property
    def is_production(self) -> bool:
        return self.security_policy.is_production

    @property
    def requires_strict_startup_security(self) -> bool:
        return self.security_policy.requires_strict_validation

    @model_validator(mode="after")
    def _validate_runtime_security(self) -> "Settings":
        # Always validate ENVIRONMENT so blank or misspelled mode names fail closed.
        policy = self.security_policy
        if policy.requires_strict_validation:
            validate_startup_settings(self)
        return self


def _has_control_or_whitespace(value: str) -> bool:
    """Reject ASCII C0/DEL, C1 controls, Unicode whitespace/separators, and format controls."""
    for ch in value:
        code = ord(ch)
        if ch.isspace() or code < 32 or 127 <= code <= 159:
            return True
        if unicodedata.category(ch) in ("Cc", "Cf", "Zs", "Zl", "Zp"):
            return True
    return False


def _has_obvious_repeating_pattern(value: str) -> bool:
    """
    Detect trivial short-period repetitions and padded/shifted repeating blocks
    without claiming to measure true cryptographic entropy.
    """
    n = len(value)
    if n < 8:
        return True
    max_offset = min(8, n // 4)
    for offset in range(max_offset + 1):
        sub = value[offset:]
        sub_len = len(sub)
        if sub_len < 16:
            break
        max_period = min(20, sub_len // 2)
        for period in range(1, max_period + 1):
            pattern = sub[:period]
            if (pattern * ((sub_len // period) + 1))[:sub_len] == sub:
                return True

    # Reject keys dominated by repeated 4-char chunks across any 4-byte aligned window
    counts: dict[str, int] = {}
    for idx in range(0, n - 3, 4):
        chunk = value[idx : idx + 4]
        counts[chunk] = counts.get(chunk, 0) + 1
    if counts and max(counts.values()) * 4 * 2 >= n:
        return True
    return False


def _validate_production_secret_key(raw_key: Any, errors: list[str]) -> None:
    if not isinstance(raw_key, str) or not raw_key.strip():
        errors.append("SECRET_KEY is missing or blank.")
        return
    if _has_control_or_whitespace(raw_key):
        errors.append("SECRET_KEY must not contain leading, trailing, internal whitespace, or control characters.")
        return

    upper = raw_key.upper()
    lower = raw_key.lower()
    if lower in _EXACT_WEAK_SECRETS or any(marker in upper for marker in _SECRET_PLACEHOLDER_MARKERS):
        errors.append("SECRET_KEY must not use a default, weak, or placeholder value.")
        return

    hex_body = raw_key[2:] if raw_key[:2].lower() == "0x" and re.fullmatch(r"[0-9a-fA-F]*", raw_key[2:]) else None
    is_hex = hex_body is not None or bool(re.fullmatch(r"[0-9a-fA-F]+", raw_key))
    if is_hex:
        candidate_hex = (hex_body if hex_body is not None else raw_key).lower()
        if len(candidate_hex) < 64 or len(set(candidate_hex)) < 10 or _has_obvious_repeating_pattern(candidate_hex):
            errors.append(
                "SECRET_KEY (hex) must contain at least 64 non-repeating hex characters (32 bytes; generate with a CSPRNG)."
            )
    else:
        if len(raw_key) < 32 or len(set(raw_key)) < 12 or _has_obvious_repeating_pattern(raw_key):
            errors.append(
                "SECRET_KEY must contain at least 32 diverse non-repeating characters (32+ bytes; generate with a CSPRNG)."
            )


def _validate_production_database_url(raw_url: Any, errors: list[str]) -> None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        errors.append("DATABASE_URL is missing or blank.")
        return

    cleaned = raw_url.strip()
    if _has_control_or_whitespace(raw_url):
        errors.append("DATABASE_URL must not contain unencoded whitespace or control characters.")
        return

    if cleaned in _DEFAULT_DEV_DATABASE_URLS:
        errors.append("DATABASE_URL must not use development or .env.example default credentials.")
        return

    try:
        parsed = urlsplit(cleaned)
    except Exception:
        errors.append("DATABASE_URL is malformed.")
        return

    scheme = (parsed.scheme or "").lower()
    if scheme != "postgresql+asyncpg":
        errors.append("DATABASE_URL must use the 'postgresql+asyncpg://' driver scheme for networked deployments.")
        return

    host = (parsed.hostname or "").strip().lower()
    if not host:
        errors.append("DATABASE_URL must specify a valid PostgreSQL host.")
        return

    db_name = (parsed.path or "").lstrip("/").strip()
    if not db_name:
        errors.append("DATABASE_URL must specify a PostgreSQL database name.")

    raw_user = parsed.username
    raw_password = parsed.password
    if not raw_user or not raw_password:
        errors.append("DATABASE_URL must include non-empty authentication credentials.")
        return

    bad_pct_re = re.compile(r"%(?![0-9a-fA-F]{2})")
    if bad_pct_re.search(raw_user) or bad_pct_re.search(raw_password):
        errors.append("DATABASE_URL contains malformed percent-encoded credentials.")
        return

    decoded_user = unquote(raw_user)
    decoded_password = unquote(raw_password)
    if _has_control_or_whitespace(decoded_user) or _has_control_or_whitespace(decoded_password):
        errors.append("DATABASE_URL credentials must not contain whitespace or control characters.")
        return
    if not decoded_user or not decoded_password:
        errors.append("DATABASE_URL credentials must not be blank.")
        return

    user_upper = decoded_user.upper()
    if any(marker in user_upper for marker in _DB_PLACEHOLDER_MARKERS):
        errors.append("DATABASE_URL must not use placeholder database usernames.")
        return

    pwd_upper = decoded_password.upper()
    pwd_lower = decoded_password.lower()
    if pwd_lower in _DB_WEAK_PASSWORDS or any(marker in pwd_upper for marker in _DB_PLACEHOLDER_MARKERS):
        errors.append("DATABASE_URL must not use placeholder or weak database credentials.")
        return

    if len(decoded_password) < MIN_PRODUCTION_DB_PASSWORD_LENGTH:
        errors.append(
            f"DATABASE_URL password must be at least {MIN_PRODUCTION_DB_PASSWORD_LENGTH} characters."
        )


def _validate_https_origin(raw_origin: Any, label: str, scope: str, errors: list[str]) -> str | None:
    if not isinstance(raw_origin, str) or not raw_origin.strip():
        errors.append(f"{label} entries must be non-empty HTTPS origins.")
        return None
    cleaned = raw_origin.strip()
    if "*" in cleaned or any(ch.isspace() for ch in cleaned):
        errors.append(f"{label} must not contain wildcard '*' or whitespace (found invalid entry '{cleaned}').")
        return None
    try:
        parsed = urlsplit(cleaned)
    except Exception:
        errors.append(f"{label} contains a malformed URL '{cleaned}'.")
        return None

    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme != "https" or not host:
        errors.append(f"{label} entries must use 'https://' with a valid host in {scope} ('{cleaned}').")
        return None
    if parsed.path not in ("", ) or parsed.query or parsed.fragment or parsed.username or parsed.password:
        errors.append(f"{label} entries must be bare origins without path, query, fragment, or userinfo ('{cleaned}').")
        return None
    if host in _LOCAL_OR_TEST_HOSTS:
        errors.append(f"{label} must not allow localhost or test hosts in {scope} ('{host}').")
        return None
    try:
        port = parsed.port
    except ValueError:
        errors.append(f"{label} contains an invalid port in '{cleaned}'.")
        return None
    return f"https://{host}:{port}" if port is not None else f"https://{host}"


def _validate_production_cors_and_siwe(settings: Settings, scope: str, errors: list[str]) -> None:
    if not isinstance(settings.cors_origins, list) or len(settings.cors_origins) == 0:
        errors.append(f"CORS_ORIGINS must define at least one explicit HTTPS origin in {scope}.")
        cors_norm: set[str] = set()
    else:
        cors_norm = set()
        for entry in settings.cors_origins:
            norm = _validate_https_origin(entry, "CORS_ORIGINS", scope, errors)
            if norm:
                cors_norm.add(norm)

    # SIWE domain
    raw_dom = (settings.siwe_domain or "").strip() if isinstance(settings.siwe_domain, str) else ""
    siwe_dom_host: str | None = None
    if not raw_dom or "*" in raw_dom or "://" in raw_dom or "/" in raw_dom or any(ch.isspace() for ch in raw_dom):
        errors.append("SIWE_DOMAIN must be a valid bare hostname without scheme, path, wildcard, or whitespace.")
    else:
        dom_part = raw_dom.split(":", 1)[0].lower()
        if not dom_part or dom_part in _LOCAL_OR_TEST_HOSTS:
            errors.append(f"SIWE_DOMAIN must not use localhost or test hostnames in {scope}.")
        else:
            if ":" in raw_dom:
                port_str = raw_dom.split(":", 1)[1]
                if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
                    errors.append("SIWE_DOMAIN port must be an integer between 1 and 65535.")
                else:
                    siwe_dom_host = dom_part
            else:
                siwe_dom_host = dom_part

    # SIWE URI
    siwe_uri_origin: str | None = None
    siwe_uri_host: str | None = None
    raw_uri = (settings.siwe_uri or "").strip() if isinstance(settings.siwe_uri, str) else ""
    if not raw_uri or "*" in raw_uri or any(ch.isspace() for ch in raw_uri):
        errors.append("SIWE_URI must be a valid non-empty HTTPS URI without wildcards or whitespace.")
    else:
        try:
            u_parsed = urlsplit(raw_uri)
            u_scheme = (u_parsed.scheme or "").lower()
            u_host = (u_parsed.hostname or "").lower()
            u_port = u_parsed.port
        except Exception:
            errors.append("SIWE_URI is malformed.")
        else:
            if u_scheme != "https" or not u_host:
                errors.append(f"SIWE_URI must use 'https://' with a valid host in {scope}.")
            elif u_host in _LOCAL_OR_TEST_HOSTS:
                errors.append(f"SIWE_URI must not reference localhost or test hostnames in {scope}.")
            else:
                siwe_uri_host = u_host
                siwe_uri_origin = f"https://{u_host}:{u_port}" if u_port is not None else f"https://{u_host}"

    # SIWE expiration
    try:
        exp_min = int(settings.siwe_expire_minutes)
    except (TypeError, ValueError):
        errors.append("SIWE_EXPIRE_MINUTES must be a positive integer.")
    else:
        if exp_min < 1 or exp_min > 60:
            errors.append(f"SIWE_EXPIRE_MINUTES must be between 1 and 60 minutes in {scope}.")

    # SIWE trusted domains
    trusted_dom_hosts: set[str] = set()
    if not isinstance(settings.siwe_trusted_domains, list) or len(settings.siwe_trusted_domains) == 0:
        errors.append(f"SIWE_TRUSTED_DOMAINS must not be empty in {scope}.")
    else:
        for dom in settings.siwe_trusted_domains:
            d_clean = (dom or "").strip() if isinstance(dom, str) else ""
            if not d_clean or "*" in d_clean or "://" in d_clean or "/" in d_clean or any(ch.isspace() for ch in d_clean):
                errors.append(f"SIWE_TRUSTED_DOMAINS contains invalid domain '{dom}'.")
                continue
            d_host = d_clean.split(":", 1)[0].lower()
            if not d_host or d_host in _LOCAL_OR_TEST_HOSTS:
                errors.append(f"SIWE_TRUSTED_DOMAINS must not allow localhost/test domain '{d_clean}' in {scope}.")
                continue
            trusted_dom_hosts.add(d_host)
        if siwe_dom_host and siwe_dom_host not in trusted_dom_hosts:
            errors.append("SIWE_DOMAIN must be included in SIWE_TRUSTED_DOMAINS.")

    # SIWE trusted origins & cross-consistency
    trusted_origins_norm: set[str] = set()
    if not isinstance(settings.siwe_trusted_origins, list) or len(settings.siwe_trusted_origins) == 0:
        errors.append(f"SIWE_TRUSTED_ORIGINS must not be empty in {scope}.")
    else:
        for entry in settings.siwe_trusted_origins:
            norm = _validate_https_origin(entry, "SIWE_TRUSTED_ORIGINS", scope, errors)
            if norm:
                trusted_origins_norm.add(norm)
        if siwe_uri_origin and siwe_uri_origin not in trusted_origins_norm:
            errors.append("SIWE_URI origin must be included in SIWE_TRUSTED_ORIGINS.")

    if siwe_uri_origin and siwe_uri_host:
        if siwe_uri_origin not in cors_norm and siwe_uri_host not in trusted_dom_hosts:
            errors.append("SIWE_URI origin must align with CORS_ORIGINS or SIWE_TRUSTED_DOMAINS.")


def _validate_production_blockchain_and_contracts(settings: Settings, scope: str, errors: list[str]) -> None:
    from web3 import Web3
    from app.core.blockchain import (
        ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        resolve_rpc_url_for_chain,
        resolve_v1_contract_address,
        resolve_v2_contract_address,
        resolve_v3_platform_fee_bps,
        resolve_v3_treasury_address,
        scrub_rpc_secrets,
        validate_abi_file,
    )
    from app.core.token_registry import (
        CHAIN_ID_ANVIL,
        CHAIN_ID_SEPOLIA,
        ETH_SENTINEL_ADDRESS,
        SEPOLIA_USDC_OFFICIAL,
        SUPPORTED_CHAIN_IDS,
        TokenRegistry,
    )

    scope_cap = scope.capitalize()

    # Chain ID
    try:
        cid = int(settings.chain_id)
    except (TypeError, ValueError):
        errors.append("CHAIN_ID must be a valid integer.")
        return

    if cid not in SUPPORTED_CHAIN_IDS:
        errors.append(f"Unsupported CHAIN_ID {cid} for {scope}.")
        return
    if cid == CHAIN_ID_ANVIL:
        errors.append(f"Local Anvil CHAIN_ID (31337) is forbidden in {scope}.")
        return

    # RPC URL (never include raw URL or secret credentials in errors)
    candidate_rpcs = [
        getattr(settings, attr, None)
        for attr in ("sepolia_web3_rpc_url", "anvil_web3_rpc_url", "web3_rpc_url")
        if getattr(settings, attr, None)
    ]
    try:
        resolved_rpc = resolve_rpc_url_for_chain(cid, settings)
    except Exception as exc:
        errors.append(scrub_rpc_secrets(str(exc), candidate_rpcs))
    else:
        rpc_parsed = urlsplit(resolved_rpc)
        if rpc_parsed.scheme.lower() != "https":
            errors.append(f"{scope_cap} Web3 RPC URL must use 'https://'.")
        rpc_upper = resolved_rpc.upper()
        if any(marker in rpc_upper for marker in _RPC_PLACEHOLDER_MARKERS):
            errors.append(f"{scope_cap} Web3 RPC URL must not contain template placeholders.")

    # Reject Anvil defaults or malformed generic contract addresses in strict deployments
    for field_name, anvil_default in (
        ("escrow_contract_address", ANVIL_DEFAULT_V1_CONTRACT_ADDRESS),
        ("escrow_v2_contract_address", ANVIL_DEFAULT_V2_CONTRACT_ADDRESS),
        ("escrow_v3_contract_address", ANVIL_DEFAULT_V3_CONTRACT_ADDRESS),
    ):
        val = getattr(settings, field_name, None)
        if val is not None and str(val).strip():
            s_val = str(val).strip()
            if not Web3.is_address(s_val):
                errors.append(f"{field_name.upper()} is not a valid EVM address.")
            elif Web3.to_checksum_address(s_val) == ETH_SENTINEL_ADDRESS:
                errors.append(f"{field_name.upper()} cannot be the zero address.")
            elif anvil_default and Web3.to_checksum_address(s_val) == Web3.to_checksum_address(anvil_default):
                errors.append(f"{field_name.upper()} cannot reference an Anvil default address in {scope}.")

    # Fresh TokenRegistry validation against candidate settings (never uses stale singleton)
    try:
        registry = TokenRegistry(settings=settings)
        v3_addr = registry.get_v3_contract_address(cid)
        gen_v3 = getattr(settings, "escrow_v3_contract_address", None)
        if gen_v3 and str(gen_v3).strip() and Web3.is_address(str(gen_v3).strip()):
            if Web3.to_checksum_address(str(gen_v3).strip()) != v3_addr:
                errors.append(
                    "ESCROW_V3_CONTRACT_ADDRESS conflicts with chain-specific V3 contract address."
                )
        for anvil_attr in (
            "anvil_escrow_contract_address",
            "anvil_escrow_v2_contract_address",
            "anvil_escrow_v3_contract_address",
        ):
            anvil_val = getattr(settings, anvil_attr, None)
            if (
                anvil_val
                and str(anvil_val).strip()
                and Web3.is_address(str(anvil_val).strip())
                and Web3.to_checksum_address(str(anvil_val).strip()) == v3_addr
            ):
                errors.append(
                    "Sepolia CipherTradeEscrowV3 address cannot reference a known Anvil deployment address."
                )
                break
    except Exception as exc:
        errors.append(scrub_rpc_secrets(str(exc), candidate_rpcs))

    # Optional V1/V2 overrides must still satisfy strict chain resolution when supplied
    for resolver in (resolve_v1_contract_address, resolve_v2_contract_address):
        try:
            resolver(cid, settings)
        except Exception as exc:
            errors.append(scrub_rpc_secrets(str(exc), candidate_rpcs))

    # Sepolia token registry config sanity (static address validation; no network calls)
    if cid == CHAIN_ID_SEPOLIA:
        usdc_raw = getattr(settings, "sepolia_usdc_contract_address", None)
        if usdc_raw is None or not str(usdc_raw).strip() or not Web3.is_address(str(usdc_raw).strip()):
            errors.append(f"SEPOLIA_USDC_CONTRACT_ADDRESS must be a valid non-zero contract address in {scope}.")
        else:
            usdc_chk = Web3.to_checksum_address(str(usdc_raw).strip())
            if usdc_chk == ETH_SENTINEL_ADDRESS:
                errors.append("SEPOLIA_USDC_CONTRACT_ADDRESS cannot be the zero address.")
            elif usdc_chk != Web3.to_checksum_address(SEPOLIA_USDC_OFFICIAL):
                errors.append(
                    f"SEPOLIA_USDC_CONTRACT_ADDRESS must match official Circle Sepolia USDC ({SEPOLIA_USDC_OFFICIAL}) in {scope}."
                )

        usdt_raw = getattr(settings, "sepolia_usdt_contract_address", None)
        if usdt_raw is not None and str(usdt_raw).strip():
            if not Web3.is_address(str(usdt_raw).strip()):
                errors.append("SEPOLIA_USDT_CONTRACT_ADDRESS is not a valid contract address.")
            elif Web3.to_checksum_address(str(usdt_raw).strip()) == ETH_SENTINEL_ADDRESS:
                errors.append("SEPOLIA_USDT_CONTRACT_ADDRESS cannot be the zero address.")
            elif (
                usdc_raw
                and Web3.is_address(str(usdc_raw).strip())
                and Web3.to_checksum_address(str(usdt_raw).strip())
                == Web3.to_checksum_address(str(usdc_raw).strip())
            ):
                errors.append("SEPOLIA_USDT_CONTRACT_ADDRESS must be distinct from SEPOLIA_USDC_CONTRACT_ADDRESS.")

    # Treasury & fee validation
    try:
        resolve_v3_treasury_address(cid, settings)
    except Exception as exc:
        errors.append(scrub_rpc_secrets(str(exc), candidate_rpcs))

    try:
        resolve_v3_platform_fee_bps(settings)
    except Exception as exc:
        errors.append(scrub_rpc_secrets(str(exc), candidate_rpcs))

    # ABI path and contract-type identity validation
    try:
        validate_abi_file(
            settings.escrow_contract_abi_path,
            "ESCROW_CONTRACT_ABI_PATH",
            default_relative="contracts/out/CipherTradeEscrow.sol/CipherTradeEscrow.json",
            expected_contract="v1",
        )
    except Exception as exc:
        errors.append(str(exc))

    try:
        validate_abi_file(
            settings.escrow_v3_contract_abi_path,
            "ESCROW_V3_CONTRACT_ABI_PATH",
            default_relative="contracts/out/CipherTradeEscrowV3.sol/CipherTradeEscrowV3.json",
            expected_contract="v3",
        )
    except Exception as exc:
        errors.append(str(exc))


def validate_startup_settings(settings: Settings) -> None:
    """
    Validate all security-critical settings for networked deployments (staging and production).

    Raises ProductionConfigurationError without exposing any secrets if validation fails.
    """
    policy = settings.security_policy
    if not policy.requires_strict_validation:
        return

    scope = "production" if policy.is_production else "staging"
    scope_cap = scope.capitalize()
    errors: list[str] = []

    if settings.debug:
        errors.append(f"DEBUG must be false in {scope}.")

    if (settings.algorithm or "").strip().upper() != "HS256":
        errors.append(f"ALGORITHM must be 'HS256' in {scope}.")

    if int(settings.access_token_expire_minutes) < 1 or int(settings.access_token_expire_minutes) > 1440:
        errors.append(f"ACCESS_TOKEN_EXPIRE_MINUTES must be between 1 and 1440 in {scope}.")

    if int(settings.refresh_token_expire_days) < 1 or int(settings.refresh_token_expire_days) > 365:
        errors.append(f"REFRESH_TOKEN_EXPIRE_DAYS must be between 1 and 365 in {scope}.")

    _validate_production_secret_key(settings.secret_key, errors)
    _validate_production_database_url(settings.database_url, errors)
    _validate_production_cors_and_siwe(settings, scope, errors)
    _validate_production_blockchain_and_contracts(settings, scope, errors)

    if errors:
        joined = " | ".join(errors)
        raise ProductionConfigurationError(f"{scope_cap} startup configuration validation failed: {joined}")


def validate_production_settings(settings: Settings) -> None:
    """Backward-compatible entry point enforcing strict startup configuration controls."""
    validate_startup_settings(settings)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
