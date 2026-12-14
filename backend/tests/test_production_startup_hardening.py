"""
Phase 6.2.2.3.10.14 (G-05) Fail-Closed Production Startup Configuration Tests.

All tests construct isolated Settings / environment overrides (`_env_file=None`
and `monkeypatch`) and never depend on any developer `.env` file on disk.
"""
from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from web3 import Web3

from app.config import (
    ProductionConfigurationError,
    Settings,
    get_environment_security_policy,
    get_settings,
    validate_production_settings,
    validate_startup_settings,
)
from app.core.blockchain import (
    ANVIL_DEFAULT_TREASURY_ADDRESS,
    ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
    ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
    ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
    get_escrow_v3_contract,
    load_contract_abi,
    load_v2_contract_abi,
    load_v3_contract_abi,
)
from app.core.token_registry import (
    CHAIN_ID_ANVIL,
    CHAIN_ID_SEPOLIA,
    SEPOLIA_USDC_OFFICIAL,
    TokenConfigurationError,
    TokenRegistry,
)
from app.main import _lifespan, create_app


SYNTH_STRONG_HEX_KEY = secrets.token_hex(32)
SYNTH_DB_SECRET = "S3cureProdDbPass_" + secrets.token_hex(12)
SYNTH_RPC_SECRET = "synthProdRpcToken" + secrets.token_hex(8)
SYNTH_RPC_URL = f"https://sepolia-rpc.example.com/v3/{SYNTH_RPC_SECRET}?api_key=synthQueryKey99"

VALID_SEPOLIA_V3 = Web3.to_checksum_address("0x1111111111111111111111111111111111111111")
VALID_SEPOLIA_USDC = Web3.to_checksum_address("0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238")
VALID_SEPOLIA_USDT = Web3.to_checksum_address("0x2222222222222222222222222222222222222222")
VALID_SEPOLIA_TREASURY = Web3.to_checksum_address("0x3333333333333333333333333333333333333333")


def _valid_prod_kwargs(**overrides) -> dict:
    base = {
        "environment": "production",
        "debug": False,
        "database_url": f"postgresql+asyncpg://cipher_prod:{SYNTH_DB_SECRET}@db.prod.internal:5432/ciphertrade",
        "secret_key": SYNTH_STRONG_HEX_KEY,
        "algorithm": "HS256",
        "access_token_expire_minutes": 30,
        "refresh_token_expire_days": 7,
        "cors_origins": ["https://app.ciphertrade.example"],
        "chain_id": 11155111,
        "sepolia_web3_rpc_url": SYNTH_RPC_URL,
        "sepolia_escrow_v3_contract_address": VALID_SEPOLIA_V3,
        "sepolia_usdc_contract_address": VALID_SEPOLIA_USDC,
        "sepolia_usdt_contract_address": VALID_SEPOLIA_USDT,
        "sepolia_treasury_address": VALID_SEPOLIA_TREASURY,
        "platform_fee_bps": 250,
        "siwe_domain": "app.ciphertrade.example",
        "siwe_uri": "https://app.ciphertrade.example",
        "siwe_expire_minutes": 5,
        "siwe_trusted_domains": ["app.ciphertrade.example", "api.ciphertrade.example"],
        "siwe_trusted_origins": ["https://app.ciphertrade.example", "https://api.ciphertrade.example"],
    }
    base.update(overrides)
    return base


# ─── A. Environment Selection Boundary ─────────────────────────────────────────


@pytest.mark.parametrize("bad_env", ["", "   ", "prd", "producton", "live", "local"])
def test_invalid_or_blank_environment_fails_closed(bad_env):
    with pytest.raises(ValidationError, match="Invalid ENVIRONMENT"):
        Settings(_env_file=None, environment=bad_env)


@pytest.mark.parametrize("non_strict_env", ["development", "dev", "test", "testing"])
def test_non_production_environments_preserve_local_dev_and_test_defaults(non_strict_env):
    cfg = Settings(_env_file=None, environment=non_strict_env)
    assert cfg.is_production is False
    assert cfg.is_staging is False
    assert cfg.requires_strict_startup_security is False
    assert cfg.secret_key == "CHANGE_ME_IN_PRODUCTION"


@pytest.mark.parametrize("prod_env", ["production", "prod", " PRODUCTION ", "Prod"])
def test_production_environment_aliases_enforce_strict_validation(prod_env):
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None, environment=prod_env)

    valid = Settings(_env_file=None, **_valid_prod_kwargs(environment=prod_env))
    assert valid.is_production is True
    assert valid.is_staging is False
    assert valid.requires_strict_startup_security is True


# ─── B. SECRET_KEY Validation ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_secret",
    [
        "",
        "   ",
        "CHANGE_ME_IN_PRODUCTION",
        "CHANGE_ME_GENERATE_A_RANDOM_64_CHAR_HEX_STRING",
        "replace_me_12345678901234567890123456789012",
        "my_test_secret_1234567890123456789012345678",
        "secret",
        "0" * 64,
        "deadbeef" * 8,
        "a1b2c3d4" * 4,  # 32 hex chars = only 16 bytes
        "ShortNonHexKey!123",  # < 32 chars
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",  # low diversity
        f"  {secrets.token_hex(32)}  ",  # surrounding whitespace
    ],
)
def test_production_rejects_missing_weak_placeholder_or_short_secret_keys(bad_secret):
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, **_valid_prod_kwargs(secret_key=bad_secret))
    err_text = str(exc_info.value)
    assert "SECRET_KEY" in err_text
    if bad_secret.strip():
        assert bad_secret.strip() not in err_text


def test_production_accepts_strong_hex_and_urlsafe_secret_keys():
    s_hex = Settings(_env_file=None, **_valid_prod_kwargs(secret_key=secrets.token_hex(32)))
    assert s_hex.is_production is True

    s_urlsafe = Settings(_env_file=None, **_valid_prod_kwargs(secret_key=secrets.token_urlsafe(32)))
    assert s_urlsafe.is_production is True


# ─── C. Mandatory Production Configuration & Consistency ──────────────────────


def test_production_rejects_debug_and_insecure_jwt_settings():
    with pytest.raises(ValidationError, match="DEBUG must be false"):
        Settings(_env_file=None, **_valid_prod_kwargs(debug=True))

    with pytest.raises(ValidationError, match="ALGORITHM must be 'HS256'"):
        Settings(_env_file=None, **_valid_prod_kwargs(algorithm="none"))

    with pytest.raises(ValidationError, match="ACCESS_TOKEN_EXPIRE_MINUTES"):
        Settings(_env_file=None, **_valid_prod_kwargs(access_token_expire_minutes=0))


@pytest.mark.parametrize(
    "bad_db,forbidden_leak",
    [
        ("", None),
        ("postgresql+asyncpg://user:password@localhost:5432/ciphertrade", "password"),
        ("postgresql+asyncpg://ciphertrade:CHANGE_ME@localhost:5432/ciphertrade", "CHANGE_ME"),
        ("sqlite+aiosqlite:///./test.db", "test.db"),
        ("postgresql://produser:VeryStr0ng!Pass_99@db.internal:5432/ciphertrade", "VeryStr0ng"),
        ("postgresql+asyncpg://produser:password@db.internal:5432/ciphertrade", "produser"),
        ("postgresql+asyncpg://produser@db.internal:5432/ciphertrade", "produser"),
        ("postgresql+asyncpg://produser:VeryStr0ng!Pass_99@db.internal:5432/", "VeryStr0ng"),
    ],
)
def test_production_rejects_insecure_database_urls_without_leaking_credentials(bad_db, forbidden_leak):
    with pytest.raises(ValidationError, match="DATABASE_URL") as exc_info:
        Settings(_env_file=None, **_valid_prod_kwargs(database_url=bad_db))
    err_text = str(exc_info.value)
    if forbidden_leak and bad_db:
        assert bad_db not in err_text


def test_production_rejects_anvil_and_unsupported_chains_or_missing_v3():
    with pytest.raises(ValidationError, match="31337"):
        Settings(_env_file=None, **_valid_prod_kwargs(chain_id=31337))

    with pytest.raises(ValidationError, match="Unsupported CHAIN_ID"):
        Settings(_env_file=None, **_valid_prod_kwargs(chain_id=999999))

    with pytest.raises(ValidationError, match="CipherTradeEscrowV3"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_escrow_v3_contract_address=None))

    with pytest.raises(ValidationError, match="ESCROW_CONTRACT_ADDRESS"):
        Settings(
            _env_file=None,
            **_valid_prod_kwargs(escrow_contract_address=ANVIL_DEFAULT_V1_CONTRACT_ADDRESS),
        )

    alt_v3 = Web3.to_checksum_address("0x4444444444444444444444444444444444444444")
    with pytest.raises(ValidationError, match="ESCROW_V3_CONTRACT_ADDRESS conflicts"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_address=alt_v3))


def test_production_rejects_insecure_or_leaking_rpc_urls():
    with pytest.raises(ValidationError, match="Sepolia Web3 RPC URL"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_web3_rpc_url=None))

    http_rpc = f"http://sepolia-rpc.example.com/v3/{SYNTH_RPC_SECRET}"
    with pytest.raises(ValidationError, match="https://") as exc_info:
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_web3_rpc_url=http_rpc))
    assert SYNTH_RPC_SECRET not in str(exc_info.value)

    placeholder_rpc = "https://eth-sepolia.example.com/v3/YOUR_API_KEY"
    with pytest.raises(ValidationError, match="placeholders"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_web3_rpc_url=placeholder_rpc))


def test_production_rejects_invalid_treasury_fee_and_token_config():
    with pytest.raises(ValidationError, match="treasury"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_treasury_address=None))

    with pytest.raises(ValidationError, match="Anvil"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_treasury_address=ANVIL_DEFAULT_TREASURY_ADDRESS))

    with pytest.raises(ValidationError, match="platform_fee_bps"):
        Settings(_env_file=None, **_valid_prod_kwargs(platform_fee_bps=501))

    with pytest.raises(ValidationError, match="SEPOLIA_USDC_CONTRACT_ADDRESS"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_usdc_contract_address=None))

    with pytest.raises(ValidationError, match="distinct from SEPOLIA_USDC_CONTRACT_ADDRESS"):
        Settings(_env_file=None, **_valid_prod_kwargs(sepolia_usdt_contract_address=VALID_SEPOLIA_USDC))


def test_production_rejects_wildcard_or_insecure_cors_and_siwe():
    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        Settings(_env_file=None, **_valid_prod_kwargs(cors_origins=["*"]))

    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        Settings(_env_file=None, **_valid_prod_kwargs(cors_origins=["http://app.ciphertrade.example"]))

    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        Settings(_env_file=None, **_valid_prod_kwargs(cors_origins=["https://localhost:5173"]))

    with pytest.raises(ValidationError, match="SIWE_DOMAIN"):
        Settings(_env_file=None, **_valid_prod_kwargs(siwe_domain="localhost"))

    with pytest.raises(ValidationError, match="SIWE_URI"):
        Settings(_env_file=None, **_valid_prod_kwargs(siwe_uri="http://app.ciphertrade.example"))

    with pytest.raises(ValidationError, match="SIWE_EXPIRE_MINUTES"):
        Settings(_env_file=None, **_valid_prod_kwargs(siwe_expire_minutes=0))

    with pytest.raises(ValidationError, match="SIWE_TRUSTED_DOMAINS"):
        Settings(_env_file=None, **_valid_prod_kwargs(siwe_trusted_domains=["app.ciphertrade.example", "testserver"]))

    with pytest.raises(ValidationError, match="SIWE_TRUSTED_DOMAINS"):
        Settings(_env_file=None, **_valid_prod_kwargs(siwe_trusted_domains=["other.ciphertrade.example"]))

    with pytest.raises(ValidationError, match="SIWE_TRUSTED_ORIGINS"):
        Settings(
            _env_file=None,
            **_valid_prod_kwargs(siwe_trusted_origins=["https://other.ciphertrade.example"]),
        )


def test_production_validates_abi_paths_without_default_fallback_masking(tmp_path: Path):
    missing_abi = str(tmp_path / "missing_custom_abi.json")
    with pytest.raises(ValidationError, match="ESCROW_CONTRACT_ABI_PATH"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_contract_abi_path=missing_abi))

    with pytest.raises(ValidationError, match="ESCROW_V3_CONTRACT_ABI_PATH"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=missing_abi))

    bad_json = tmp_path / "bad_v3_abi.json"
    bad_json.write_text('{"abi": []}', encoding="utf-8")
    with pytest.raises(ValidationError, match="ESCROW_V3_CONTRACT_ABI_PATH"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(bad_json)))

    real_v3_path = Path(__file__).resolve().parents[2] / "contracts" / "out" / "CipherTradeEscrowV3.sol" / "CipherTradeEscrowV3.json"
    custom_v3_abi = tmp_path / "custom_v3_abi.json"
    custom_v3_abi.write_text(real_v3_path.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(custom_v3_abi)))
    assert cfg.is_production is True


# ─── D. Startup & Lifespan Enforcement + Secret Hygiene ───────────────────────


@pytest.mark.asyncio
async def test_startup_and_lifespan_fail_closed_before_serving_and_never_leak_secrets(monkeypatch, caplog):
    get_settings.cache_clear()
    try:
        # 1. Env override triggers ValidationError at create_app() before app serves anything
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setenv("SECRET_KEY", "CHANGE_ME_IN_PRODUCTION")
        monkeypatch.setenv("WEB3_RPC_URL", f"https://rpc.example.com/v3/{SYNTH_RPC_SECRET}")
        get_settings.cache_clear()

        with pytest.raises((ValidationError, ProductionConfigurationError)):
            create_app()

        # 2. Cached singleton mutated to production after creation -> create_app() and _lifespan() fail closed
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.delenv("WEB3_RPC_URL", raising=False)
        get_settings.cache_clear()

        dev_settings = Settings(_env_file=None, environment="development")
        monkeypatch.setattr(dev_settings, "environment", "production")
        monkeypatch.setattr(dev_settings, "secret_key", "weak_placeholder_secret_key_for_test_123456")
        monkeypatch.setattr(dev_settings, "sepolia_web3_rpc_url", SYNTH_RPC_URL)
        monkeypatch.setattr(
            dev_settings,
            "database_url",
            f"postgresql+asyncpg://produser:{SYNTH_DB_SECRET}@db.internal:5432/ciphertrade",
        )

        with patch("app.main.get_settings", return_value=dev_settings):
            with caplog.at_level(logging.CRITICAL):
                with pytest.raises(ProductionConfigurationError) as exc_info:
                    create_app()

            err_msg = str(exc_info.value)
            assert "Production startup configuration validation failed" in err_msg
            assert SYNTH_RPC_SECRET not in err_msg
            assert "synthQueryKey99" not in err_msg
            assert SYNTH_DB_SECRET not in err_msg
            assert "weak_placeholder" not in err_msg
            for rec in caplog.records:
                assert SYNTH_RPC_SECRET not in rec.getMessage()
                assert SYNTH_DB_SECRET not in rec.getMessage()

            # Direct lifespan invocation (ASGI server startup guard) also fails closed before yielding
            dummy_app = object()
            with pytest.raises(ProductionConfigurationError):
                async with _lifespan(dummy_app):  # type: ignore[arg-type]
                    pytest.fail("Lifespan must not yield when production settings fail validation")
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_valid_production_startup_serves_sanitized_endpoints_without_secret_leakage(db_session, monkeypatch):
    import uuid
    from app.core.database import get_db
    from app.core.security import create_access_token
    from app.models.models import User, UserRole

    valid_prod = Settings(_env_file=None, **_valid_prod_kwargs())
    with patch("app.main.get_settings", return_value=valid_prod), patch(
        "app.core.security.get_settings", return_value=valid_prod
    ), patch("app.services.escrow_service.get_settings", return_value=valid_prod), patch(
        "app.core.blockchain.get_settings", return_value=valid_prod
    ), patch("app.core.token_registry.get_settings", return_value=valid_prod):
        user = User(
            id=uuid.uuid4(),
            email=f"g05-prod-{uuid.uuid4().hex[:8]}@example.com",
            display_name="G05 Prod User",
            primary_role=UserRole.BUYER,
            hashed_password="pw",
        )
        db_session.add(user)
        await db_session.commit()
        token = create_access_token(str(user.id), {"role": "buyer"})

        async def _override_db():
            yield db_session

        app = create_app()
        app.dependency_overrides[get_db] = _override_db
        assert app.docs_url is None
        assert app.redoc_url is None

        async with _lifespan(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="https://app.ciphertrade.example") as ac:
                health_resp = await ac.get("/health")
                assert health_resp.status_code == 200
                assert health_resp.json() == {"status": "ok", "version": "0.1.0"}

                unauth_info = await ac.get("/api/v1/escrow/contract-info")
                assert unauth_info.status_code == 401

                info_resp = await ac.get(
                    "/api/v1/escrow/contract-info",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert info_resp.status_code == 200
                body = info_resp.text
                payload = info_resp.json()
                assert payload["chain_id"] == 11155111
                assert payload["v3_address"] == VALID_SEPOLIA_V3
                assert SYNTH_STRONG_HEX_KEY not in body
                assert SYNTH_DB_SECRET not in body
                assert SYNTH_RPC_SECRET not in body
                assert "synthQueryKey99" not in body
                assert "[REDACTED]" in payload["rpc_url"]


def test_pydantic_validation_errors_hide_secret_inputs():
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, **_valid_prod_kwargs(platform_fee_bps=501))
    text = str(exc_info.value)
    assert SYNTH_STRONG_HEX_KEY not in text
    assert SYNTH_DB_SECRET not in text
    assert SYNTH_RPC_SECRET not in text
    assert "synthQueryKey99" not in text


def test_validate_production_settings_direct_invocation():
    dev_cfg = Settings(_env_file=None, environment="development")
    validate_production_settings(dev_cfg)  # No-op for development
    validate_startup_settings(dev_cfg)


# ─── E. Phase 6.2.2.3.10.16 Remediations (AUD-10.15-01 .. AUD-10.15-04) ──────────


@pytest.mark.asyncio
async def test_aud10_15_01_staging_security_policy_and_startup_enforcement(monkeypatch):
    # Policy distinction preserved: staging != production, but strict validation is active
    stg_policy = get_environment_security_policy("staging")
    assert stg_policy.is_staging is True
    assert stg_policy.is_production is False
    assert stg_policy.requires_strict_validation is True
    assert stg_policy.allows_local_defaults is False

    # 1. Default staging rejects insecure dev defaults
    with pytest.raises(ValidationError, match="Staging startup configuration validation failed") as exc_default:
        Settings(_env_file=None, environment="staging")
    err_default = str(exc_default.value)
    for expected_msg in ("SECRET_KEY", "DATABASE_URL", "CORS_ORIGINS", "SIWE_DOMAIN", "SIWE_URI", "31337"):
        assert expected_msg in err_default

    # 2. Individual staging failures against valid Sepolia baseline
    def _staging_kwargs(**overrides):
        return _valid_prod_kwargs(environment="staging", **overrides)

    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None, **_staging_kwargs(secret_key="CHANGE_ME_IN_PRODUCTION"))
    with pytest.raises(ValidationError, match="DEBUG must be false"):
        Settings(_env_file=None, **_staging_kwargs(debug=True))
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(_env_file=None, **_staging_kwargs(database_url="sqlite+aiosqlite:///./staging.db"))
    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        Settings(_env_file=None, **_staging_kwargs(cors_origins=["http://localhost:5173"]))
    with pytest.raises(ValidationError, match="SIWE_DOMAIN"):
        Settings(_env_file=None, **_staging_kwargs(siwe_domain="localhost"))
    with pytest.raises(ValidationError, match="31337"):
        Settings(_env_file=None, **_staging_kwargs(chain_id=31337))
    with pytest.raises(ValidationError, match="CipherTradeEscrowV3"):
        Settings(_env_file=None, **_staging_kwargs(sepolia_escrow_v3_contract_address=None))

    # 3. Valid staging Sepolia config passes cleanly while keeping is_staging=True, is_production=False
    valid_stg = Settings(_env_file=None, **_staging_kwargs())
    assert valid_stg.is_staging is True
    assert valid_stg.is_production is False
    assert valid_stg.requires_strict_startup_security is True

    # 4. Real create_app() and _lifespan() enforce staging fail-closed controls on mutated settings too
    mutated_dev = Settings(_env_file=None, environment="development")
    monkeypatch.setattr(mutated_dev, "environment", "staging")
    with patch("app.main.get_settings", return_value=mutated_dev):
        with pytest.raises(ProductionConfigurationError, match="Staging startup configuration validation failed"):
            create_app()
        with pytest.raises(ProductionConfigurationError, match="Staging startup configuration validation failed"):
            async with _lifespan(object()):  # type: ignore[arg-type]
                pytest.fail("Staging lifespan must not yield with insecure defaults")

    with patch("app.main.get_settings", return_value=valid_stg):
        app_stg = create_app()
        async with _lifespan(app_stg):
            async with AsyncClient(transport=ASGITransport(app=app_stg), base_url="https://app.ciphertrade.example") as ac:
                r = await ac.get("/health")
                assert r.status_code == 200


def test_aud10_15_02_abi_identity_and_sepolia_anvil_address_rejection(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[2]
    v1_path = repo_root / "contracts" / "out" / "CipherTradeEscrow.sol" / "CipherTradeEscrow.json"
    v2_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV2.sol" / "CipherTradeEscrowV2.json"
    v3_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV3.sol" / "CipherTradeEscrowV3.json"

    # 1. Valid V3 artifact accepted cleanly (including custom path copy & additive getter)
    v3_data = json.loads(v3_path.read_text(encoding="utf-8"))
    v3_custom = tmp_path / "v3_additive.json"
    v3_additive_abi = list(v3_data["abi"]) + [{"type": "function", "name": "futureHelperGetter", "inputs": [], "outputs": []}]
    v3_custom.write_text(json.dumps({"abi": v3_additive_abi}), encoding="utf-8")
    cfg_ok = Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(v3_custom)))
    assert cfg_ok.is_production is True

    # 2. V1 ABI and V2 ABI supplied as V3 ABI must be rejected at startup AND in load_v3_contract_abi
    with pytest.raises(ValidationError, match="V3 contract ABI signatures"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(v1_path)))
    with pytest.raises(ValidationError, match="V3 contract ABI signatures"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(v2_path)))

    assert load_v3_contract_abi(configured_path=v1_path) is None
    assert load_v3_contract_abi(configured_path=v2_path) is None
    assert load_v3_contract_abi(configured_path=v3_custom) is not None

    # 3. Missing required V3 signature / malformed entry / wrong V1 ABI rejected
    v3_partial = tmp_path / "v3_missing_sig.json"
    partial_abi = [e for e in v3_data["abi"] if not (e.get("type") == "function" and e.get("name") == "feeBps")]
    v3_partial.write_text(json.dumps({"abi": partial_abi}), encoding="utf-8")
    with pytest.raises(ValidationError, match="feeBps/0"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(v3_partial)))

    v3_malformed = tmp_path / "v3_malformed_entry.json"
    v3_malformed.write_text(json.dumps({"abi": [{"type": "function", "name": "", "inputs": []}]}), encoding="utf-8")
    with pytest.raises(ValidationError, match="malformed function ABI entry"):
        Settings(_env_file=None, **_valid_prod_kwargs(escrow_v3_contract_abi_path=str(v3_malformed)))

    # 4. Anvil default V1/V2 & configured Anvil V3 addresses rejected as SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS
    for bad_sep_v3 in (
        ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
    ):
        with pytest.raises(ValidationError, match="Anvil deployment address"):
            Settings(_env_file=None, **_valid_prod_kwargs(sepolia_escrow_v3_contract_address=bad_sep_v3))
        reg_bad = TokenRegistry(
            settings=Settings(_env_file=None, environment="development", sepolia_escrow_v3_contract_address=bad_sep_v3)
        )
        with pytest.raises(TokenConfigurationError, match="Anvil"):
            reg_bad.get_v3_contract_address(CHAIN_ID_SEPOLIA)

    custom_anvil_v3 = Web3.to_checksum_address("0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0")
    with pytest.raises(ValidationError, match="Anvil deployment address"):
        Settings(
            _env_file=None,
            **_valid_prod_kwargs(
                anvil_escrow_v3_contract_address=custom_anvil_v3,
                sepolia_escrow_v3_contract_address=custom_anvil_v3,
            ),
        )


def test_aud10_15_03_secret_key_repetition_whitespace_and_csprng_acceptance():
    bad_keys = [
        "0123456789abcdef" * 4,  # 64 hex chars, 16 distinct, exact 16-char repeat
        "abc123def456" * 6,  # 12-char repeating pattern
        "pfx_" + ("ab12cd34ef56" * 5),  # shifted/block repeat
        "abcd efgh ijkl mnop qrst uvwx yz12 3456",  # internal whitespace
        "abcd\tefghijklmnopqrstuvwxyz1234567890",  # control/tab char
        "abcd\nefghijklmnopqrstuvwxyz1234567890",  # newline char
        "0x" + ("a1b2c3d4" * 4),  # short 0x-prefixed 16-byte hex
        "0X" + ("abcdef123456" * 3),  # short 0X-prefixed 18-byte hex
    ]
    for bad_key in bad_keys:
        with pytest.raises(ValidationError, match="SECRET_KEY") as exc_info:
            Settings(_env_file=None, **_valid_prod_kwargs(secret_key=bad_key))
        err_text = str(exc_info.value)
        assert bad_key not in err_text
        if len(bad_key) not in (32, 64):
            assert str(len(bad_key)) not in err_text

    # Genuine CSPRNG keys (repeated runs) must pass reliably
    for _ in range(25):
        rand_hex = secrets.token_hex(32)
        rand_b64 = secrets.token_urlsafe(32)
        assert Settings(_env_file=None, **_valid_prod_kwargs(secret_key=rand_hex)).is_production
        assert Settings(_env_file=None, **_valid_prod_kwargs(secret_key=rand_b64)).is_production


def test_aud10_15_04_database_url_decoded_credentials_and_preservation():
    bad_urls = [
        ("postgresql+asyncpg://u:x@db.internal:5432/db", "x"),
        ("postgresql+asyncpg://u:short11char@db.internal:5432/db", "short11char"),
        ("postgresql+asyncpg://u:CHANGE%5FME@db.internal:5432/db", "CHANGE%5FME"),
        ("postgresql+asyncpg://u:my%5FCHANGE_ME_pwd@db.internal:5432/db", "CHANGE"),
        ("postgresql+asyncpg://CHANGE%5FME:StrongPass!12345@db.internal:5432/db", "StrongPass"),
        ("postgresql+asyncpg://u:pass%20%20%20%20%20%20%20%20@db.internal:5432/db", "pass%20"),
        ("postgresql+asyncpg://:StrongPass!12345@db.internal:5432/db", "StrongPass"),
        ("postgresql+asyncpg://u:@db.internal:5432/db", "db.internal"),
        ("postgresql+asyncpg://u:bad%ZZpass12345@db.internal:5432/db", "bad%ZZpass"),
        ("postgresql+asyncpg://u:badtrailing12%@db.internal:5432/db", "badtrailing12"),
        ("sqlite+aiosqlite:///./prod_forbidden.db", "prod_forbidden.db"),
    ]
    for bad_dsn, leaked_marker in bad_urls:
        with pytest.raises(ValidationError, match="DATABASE_URL") as exc_info:
            Settings(_env_file=None, **_valid_prod_kwargs(database_url=bad_dsn))
        err_text = str(exc_info.value)
        assert bad_dsn not in err_text
        if len(leaked_marker) >= 4:
            assert leaked_marker not in err_text

    # Valid percent-encoded 12+ char credential is accepted AND original DSN preserved verbatim for SQLAlchemy
    encoded_dsn = "postgresql+asyncpg://cipher_prod:Str0ng%40Pass%212026@db.internal:5432/ciphertrade"
    cfg_enc = Settings(_env_file=None, **_valid_prod_kwargs(database_url=encoded_dsn))
    assert cfg_enc.database_url == encoded_dsn

    # Development mode continues accepting local SQLite cleanly
    dev_sqlite = Settings(_env_file=None, environment="development", database_url="sqlite+aiosqlite:///./dev.db")
    assert dev_sqlite.database_url == "sqlite+aiosqlite:///./dev.db"


# ─── F. Phase 6.2.2.3.10.18 Remediations (AUD-10.17-01 .. AUD-10.17-03) ──────────


def test_aud10_17_01_database_url_decoded_controls_and_special_chars():
    bad_cases = [
        ("postgresql+asyncpg://u:Str0ng%00Pass12@db.internal:5432/db", "Str0ng%00Pass12"),
        ("postgresql+asyncpg://u:Str0ng%0aPass12@db.internal:5432/db", "Str0ng%0aPass12"),
        ("postgresql+asyncpg://u:Str0ng%09Pass12@db.internal:5432/db", "Str0ng%09Pass12"),
        ("postgresql+asyncpg://u:Str0ng%7fPass12@db.internal:5432/db", "Str0ng%7fPass12"),
        ("postgresql+asyncpg://u:Str0ng%20Pass12@db.internal:5432/db", "Str0ng%20Pass12"),
        ("postgresql+asyncpg://u:" + ("%00" * 12) + "@db.internal:5432/db", "db.internal"),
        ("postgresql+asyncpg://u:Str0ng%c2%a0Pass1@db.internal:5432/db", "Str0ng%c2%a0Pass1"),
        ("postgresql+asyncpg://u:Str0ng%e2%80%8bPass@db.internal:5432/db", "Str0ng%e2%80%8bPass"),
        ("postgresql+asyncpg://usr%00prod:StrongPass!1234@db.internal:5432/db", "StrongPass!1234"),
        ("postgresql+asyncpg://usr%20prod:StrongPass!1234@db.internal:5432/db", "StrongPass!1234"),
        ("postgresql+asyncpg://usr%0aprod:StrongPass!1234@db.internal:5432/db", "StrongPass!1234"),
        ("postgresql+asyncpg://usr%09prod:StrongPass!1234@db.internal:5432/db", "StrongPass!1234"),
        ("postgresql+asyncpg://usr%7fprod:StrongPass!1234@db.internal:5432/db", "StrongPass!1234"),
        ("postgresql+asyncpg://u:StrongPass 1234@db.internal:5432/db", "StrongPass"),
        ("postgresql+asyncpg://u:Strong\tPass1234@db.internal:5432/db", "Strong"),
        ("postgresql+asyncpg://u:Bad%G1Pass1234@db.internal:5432/db", "Bad%G1Pass1234"),
        ("postgresql+asyncpg://u:Abcd1234567@db.internal:5432/db", "Abcd1234567"),
    ]
    for bad_dsn, secret_marker in bad_cases:
        with pytest.raises(ValidationError, match="DATABASE_URL") as exc_info:
            Settings(_env_file=None, **_valid_prod_kwargs(database_url=bad_dsn))
        err_text = str(exc_info.value)
        assert bad_dsn not in err_text
        assert secret_marker not in err_text

    # Exactly 12 decoded chars, valid percent-encoded special chars (@ ! # $ / ?), IPv4, and IPv6 pass & stay unmutated
    valid_dsns = [
        ("postgresql+asyncpg://u:Abcd12345678@db.internal:5432/ciphertrade", 12),
        ("postgresql+asyncpg://user%40prod:P%40ss%21%23%24_2026@db.internal:5432/ciphertrade", 12),
        ("postgresql+asyncpg://user%40prod:P%40ss%21%23%24%2F%3F2026@db.internal:5432/ciphertrade", 13),
        ("postgresql+asyncpg://cipher_prod:Str0ngPass!1234@10.0.0.25:5432/ciphertrade", 15),
        ("postgresql+asyncpg://cipher_prod:Str0ngPass!1234@[2001:db8::10]:5432/ciphertrade", 15),
    ]
    for dsn, expected_pwd_len in valid_dsns:
        cfg = Settings(_env_file=None, **_valid_prod_kwargs(database_url=dsn))
        assert cfg.database_url == dsn
        sa_url = make_url(cfg.database_url)
        assert sa_url.password is not None and len(sa_url.password) == expected_pwd_len


def test_aud10_17_02_runtime_abi_identity_across_v1_v2_v3(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[2]
    v1_path = repo_root / "contracts" / "out" / "CipherTradeEscrow.sol" / "CipherTradeEscrow.json"
    v2_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV2.sol" / "CipherTradeEscrowV2.json"
    v3_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV3.sol" / "CipherTradeEscrowV3.json"

    # Default runtime loaders succeed and match expected contract signatures
    assert load_contract_abi() is not None
    assert load_v2_contract_abi() is not None
    assert load_v3_contract_abi() is not None

    # Valid custom paths succeed for V1, V2, and V3
    for loader, src_path, name in (
        (load_contract_abi, v1_path, "custom_v1.json"),
        (load_v2_contract_abi, v2_path, "custom_v2.json"),
        (load_v3_contract_abi, v3_path, "custom_v3.json"),
    ):
        custom_p = tmp_path / name
        custom_p.write_text(src_path.read_text(encoding="utf-8"), encoding="utf-8")
        assert loader(configured_path=custom_p) is not None

    # Cross-contract mismatches must fail closed (return None) across all three runtime loaders
    assert load_contract_abi(configured_path=v2_path) is None
    assert load_contract_abi(configured_path=v3_path) is None
    assert load_v2_contract_abi(configured_path=v1_path) is None
    assert load_v2_contract_abi(configured_path=v3_path) is None
    assert load_v3_contract_abi(configured_path=v1_path) is None
    assert load_v3_contract_abi(configured_path=v2_path) is None

    # Partial, malformed, and missing custom ABI files must fail closed without falling back
    v2_data = json.loads(v2_path.read_text(encoding="utf-8"))
    partial_v2 = tmp_path / "partial_v2.json"
    partial_v2.write_text(
        json.dumps({"abi": [e for e in v2_data["abi"] if e.get("name") != "hashBuyerConsent"]}),
        encoding="utf-8",
    )
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{bad json", encoding="utf-8")
    missing = tmp_path / "does_not_exist.json"
    for bad_path in (partial_v2, malformed, missing):
        assert load_contract_abi(configured_path=bad_path) is None
        assert load_v2_contract_abi(configured_path=bad_path) is None
        assert load_v3_contract_abi(configured_path=bad_path) is None


def test_aud10_17_02_sepolia_v3_anvil_rejection_and_custom_preservation(monkeypatch):
    from app.core import blockchain

    # Known Anvil defaults (V1, V2, V3 — even with anvil_escrow_v3_contract_address=None) rejected on Sepolia
    for bad_anvil in (
        ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
    ):
        with pytest.raises(ValidationError, match="Anvil"):
            Settings(
                _env_file=None,
                **_valid_prod_kwargs(
                    anvil_escrow_v3_contract_address=None,
                    sepolia_escrow_v3_contract_address=bad_anvil,
                ),
            )
        dev_cfg = Settings(
            _env_file=None,
            environment="development",
            anvil_escrow_v3_contract_address=None,
            sepolia_escrow_v3_contract_address=bad_anvil,
        )
        reg = TokenRegistry(settings=dev_cfg)
        with pytest.raises(TokenConfigurationError, match="Anvil"):
            reg.get_v3_contract_address(CHAIN_ID_SEPOLIA)

        monkeypatch.setattr(blockchain, "get_settings", lambda cfg=dev_cfg: cfg)
        with pytest.raises(ValueError, match="Anvil"):
            get_escrow_v3_contract(w3=MagicMock(), chain_id=CHAIN_ID_SEPOLIA)

    # Configured custom Anvil V3 address collision rejected at TokenRegistry, get_escrow_v3_contract, & startup
    custom_anvil_v3 = Web3.to_checksum_address("0x4444444444444444444444444444444444444444")
    dev_collision = Settings(
        _env_file=None,
        environment="development",
        anvil_escrow_v3_contract_address=custom_anvil_v3,
        sepolia_escrow_v3_contract_address=custom_anvil_v3,
    )
    with pytest.raises(TokenConfigurationError, match="Anvil"):
        TokenRegistry(settings=dev_collision).get_v3_contract_address(CHAIN_ID_SEPOLIA)
    monkeypatch.setattr(blockchain, "get_settings", lambda: dev_collision)
    with pytest.raises(ValueError, match="Anvil"):
        get_escrow_v3_contract(w3=MagicMock(), chain_id=CHAIN_ID_SEPOLIA)

    # Valid distinct Sepolia V3 address AND local Anvil V3 resolution both preserved
    valid_sep_cfg = Settings(
        _env_file=None,
        environment="development",
        anvil_escrow_v3_contract_address=ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        sepolia_escrow_v3_contract_address=VALID_SEPOLIA_V3,
    )
    valid_reg = TokenRegistry(settings=valid_sep_cfg)
    assert valid_reg.get_v3_contract_address(CHAIN_ID_SEPOLIA) == VALID_SEPOLIA_V3
    assert valid_reg.get_v3_contract_address(CHAIN_ID_ANVIL) == ANVIL_DEFAULT_V3_CONTRACT_ADDRESS


def test_aud10_17_03_staging_vs_production_diagnostic_wording(tmp_path: Path):
    bad_abi = str(tmp_path / "missing_abi.json")
    for env_name, expected_cap, expected_lower, forbidden_lower in (
        ("staging", "Staging startup configuration validation failed", "staging", "production"),
        ("production", "Production startup configuration validation failed", "production", "staging"),
    ):
        for field_overrides, pattern in (
            ({"debug": True}, f"DEBUG must be false in {expected_lower}"),
            ({"chain_id": 31337}, f"forbidden in {expected_lower}"),
            ({"sepolia_web3_rpc_url": f"http://rpc.example.com/v3/{SYNTH_RPC_SECRET}"}, f"{expected_lower.capitalize()} Web3 RPC URL must use 'https://'"),
            ({"secret_key": "short_weak"}, "SECRET_KEY"),
            ({"database_url": f"postgresql+asyncpg://u:{SYNTH_DB_SECRET}@/"}, "DATABASE_URL"),
            ({"sepolia_escrow_v3_contract_address": None}, "CipherTradeEscrowV3"),
            ({"escrow_v3_contract_abi_path": bad_abi}, "ESCROW_V3_CONTRACT_ABI_PATH"),
        ):
            with pytest.raises(ValidationError) as exc_info:
                Settings(_env_file=None, **_valid_prod_kwargs(environment=env_name, **field_overrides))
            err = str(exc_info.value)
            assert expected_cap in err
            assert pattern in err
            assert f"in {forbidden_lower}" not in err
            assert SYNTH_RPC_SECRET not in err
            assert SYNTH_DB_SECRET not in err
            assert SYNTH_STRONG_HEX_KEY not in err


def test_sep_41_03_official_sepolia_usdc_startup_validation():
    """SEP-41-03: Staging/production Sepolia startup enforces official Circle Sepolia USDC address."""
    official_checksum = Web3.to_checksum_address(SEPOLIA_USDC_OFFICIAL)
    lowercase_official = official_checksum.lower()
    mixed_case_official = "0x1c7d4B196Cb0C7B01d743Fbc6116a902379C7238"

    # Official checksum, lowercase, and mixed-case variants accepted in staging and production
    for env_name in ("staging", "production"):
        for valid_addr in (official_checksum, lowercase_official, mixed_case_official):
            cfg = Settings(
                _env_file=None,
                **_valid_prod_kwargs(environment=env_name, sepolia_usdc_contract_address=valid_addr),
            )
            assert cfg.requires_strict_startup_security is True

    # Wrong non-zero USDC address rejected in Sepolia mode without leaking secrets
    wrong_usdc = Web3.to_checksum_address("0x4444444444444444444444444444444444444444")
    for env_name in ("staging", "production"):
        with pytest.raises(ValidationError, match=SEPOLIA_USDC_OFFICIAL) as exc_wrong:
            Settings(
                _env_file=None,
                **_valid_prod_kwargs(environment=env_name, sepolia_usdc_contract_address=wrong_usdc),
            )
        assert SYNTH_RPC_SECRET not in str(exc_wrong.value)
        assert SYNTH_DB_SECRET not in str(exc_wrong.value)

    # Zero, malformed, and missing SEPOLIA_USDC_CONTRACT_ADDRESS rejected in Sepolia mode
    for bad_addr in (None, "", "   ", "not-an-address", "0x0000000000000000000000000000000000000000"):
        with pytest.raises(ValidationError, match="SEPOLIA_USDC_CONTRACT_ADDRESS"):
            Settings(_env_file=None, **_valid_prod_kwargs(sepolia_usdc_contract_address=bad_addr))

    # Local Anvil development remains unaffected when SEPOLIA_USDC_CONTRACT_ADDRESS is omitted
    dev_cfg = Settings(
        _env_file=None,
        environment="development",
        chain_id=CHAIN_ID_ANVIL,
        sepolia_usdc_contract_address=None,
    )
    assert dev_cfg.chain_id == CHAIN_ID_ANVIL
    assert dev_cfg.sepolia_usdc_contract_address is None
    dev_registry = TokenRegistry(settings=dev_cfg)
    assert dev_registry.get_token(CHAIN_ID_ANVIL, "ETH").chain_id == CHAIN_ID_ANVIL
