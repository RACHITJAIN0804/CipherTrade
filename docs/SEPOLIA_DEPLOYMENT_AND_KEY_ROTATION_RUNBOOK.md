# CipherTrade — Sepolia Deployment & Key-Rotation Runbook

> **Scope:** Controlled Ethereum Sepolia testnet (`chain_id = 11155111`) deployment rehearsal, Ownable2Step ownership handoff, RPC/signer key rotation, and incident response for `CipherTradeEscrowV3` and the CipherTrade FastAPI backend.
>
> **Important:** Commands in Sections C–F are **operator actions** to run intentionally from an isolated operator shell. Do **not** commit real `.env` files, private keys, keystores, or provider RPC URLs to Git, CI logs, screenshots, or reports. A Sepolia testnet rehearsal is **not** production mainnet authorization.

---

## A. Preconditions

1. **Tooling & Compiler Versions**
   - Foundry (`forge`, `cast`) — tested with `forge 1.8.5` targeting Solidity `pragma solidity ^0.8.24`.
   - Python backend virtual environment (`backend/.venv`) with project dependencies installed (`fastapi`, `web3`, `eth-account`, `pydantic-settings`, `alembic`, `pytest`).
   - Git working tree verified at the audited baseline commit with clean formatting/diffs.
2. **Network & Chain ID**
   - Target chain ID MUST be `11155111` (Sepolia). Local Anvil defaults (`31337`, `127.0.0.1`, `localhost`, `0.0.0.0`, `::1`, and Anvil accounts/addresses) are strictly rejected for Sepolia runtime operation.
3. **Token Addresses (Sepolia)**
   - **USDC (`USDC_TOKEN` / `SEPOLIA_USDC_CONTRACT_ADDRESS`):** Official Circle Sepolia USDC (`0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238`, 6 decimals). `DeployV3.s.sol` enforces deployed bytecode AND `decimals() == 6` prior to broadcast, and networked backend startup (`staging`/`production`/`prod`) enforces `SEPOLIA_USDC_CONTRACT_ADDRESS == 0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238`.
   - **USDT (`DEPLOY_MOCK_USDT` or `USDT_TOKEN` / `SEPOLIA_USDT_CONTRACT_ADDRESS`):** Project-controlled `MockUSDT` (6 decimals, void-return ERC-20 semantics, `Ownable2Step` owner-only `mint()`). Choose **either** `DEPLOY_MOCK_USDT=true` **or** an existing 6-decimal `USDT_TOKEN` address (`DeployV3.s.sol` rejects setting both).
4. **Treasury & Fee Configuration**
   - `TREASURY` (script) and `SEPOLIA_TREASURY_ADDRESS` (backend) must be a valid non-zero checksummed Sepolia wallet/multisig — **never** Anvil account #4 (`0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65`).
   - `PLATFORM_FEE_BPS` must satisfy `0 <= PLATFORM_FEE_BPS <= 500` (contract `MAX_FEE_BPS = 500`, default `250` = 2.50%) and must match on-chain `V3.feeBps()`.
   - Keep `SEPOLIA_PARITY_CACHE_TTL_SECONDS=0` so backend performs live on-chain `V3.treasury()` and `V3.feeBps()` parity checks before deal/consent creation.
5. **Deployment Signer, Arbitrator, & Ownership Separation**
   - `INITIAL_OWNER` must be non-zero and **must equal the broadcasting deployer address** (`DeployV3.s.sol` reverts `DeployerMustEqualInitialOwner` otherwise).
   - `FOUNDRY_DEFAULT_SENDER` (`0x1804c8AB1F12E6bbf3894d4083f33e07309d1f38`) is blocked off Anvil when `PRIVATE_KEY` is omitted (`DefaultSenderNotAllowed`). Use a Foundry keystore (`--account`), hardware wallet, or an isolated process-scoped `PRIVATE_KEY`.
   - `ARBITRATOR` must be a dedicated non-zero address (immutable once `CipherTradeEscrowV3` is deployed).
   - `INITIAL_OWNER`, `ARBITRATOR`, `TREASURY`, and optional `NEW_OWNER` must all be **pairwise distinct** (`DeployV3.s.sol` reverts `DuplicatePrivilegedRole` / `InvalidNewOwner` otherwise).
   - `NEW_OWNER` (optional) initiates `Ownable2Step` handoff to a cold/multisig owner on both `CipherTradeEscrowV3` and newly deployed `MockUSDT` (when `DEPLOY_MOCK_USDT=true`).

---

## B. Environment Variable Checklist

Variables correspond directly to `backend/.env.example`, `backend/app/config.py`, and `contracts/script/DeployV3.s.sol`.

> **Working Directory & `.env` Loading Assumption:** `Settings` loads `.env` from the active process working directory (`env_file=".env"`). Launch `uvicorn` or backend scripts from `backend/` (so `backend/.env` is loaded) or inject all required variables into the process environment. `resolve_strict_abi_path()` resolves both repo-root defaults (`contracts/out/...`) and `backend/.env.example` paths (`../contracts/out/...`) across repo root and `backend/` CWDs.
>
> **Environment Policy Modes:** `staging`, `production`, and `prod` all enforce strict fail-closed validation via `validate_startup_settings()`. Only `development`, `dev`, `test`, and `testing` permit local SQLite/Anvil/dev defaults; blank or unknown `ENVIRONMENT` values fail closed.

### Mandatory for Networked Sepolia Backend Runtime (`ENVIRONMENT=staging|production|prod`)
| Variable | Enforced Constraints (`validate_startup_settings()`) |
| --- | --- |
| `ENVIRONMENT` | Set to `staging`, `production`, or `prod` (staging keeps `is_staging=True` diagnostics cleanly separated from `production`/`prod`). |
| `DEBUG` | Must be `false`. |
| `SECRET_KEY` | Generate with a CSPRNG (`python -c "import secrets; print(secrets.token_hex(32))"`): `>= 64` non-repeating hex chars (excluding optional `0x`) or `>= 32` diverse non-repeating chars; no whitespace or control characters; never `CHANGE_ME*`. *(Static checks cannot mathematically prove entropy; CSPRNG generation is mandatory.)* |
| `DATABASE_URL` | Must use `postgresql+asyncpg://...` with non-empty host and database name, non-default/non-placeholder decoded username and password, **decoded password length `>= 12` chars**, no raw or percent-encoded whitespace/control characters, and no malformed `%` escapes. Valid percent-encoded special characters (e.g. `@`, `!`, `#`, `$`) are decoded for checks while keeping stored `DATABASE_URL` verbatim. |
| `ALGORITHM` / `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` | Defaults (`HS256`, `60`, `7`) satisfy strict bounds: `ALGORITHM=HS256`, `1 <= ACCESS_TOKEN_EXPIRE_MINUTES <= 1440`, `1 <= REFRESH_TOKEN_EXPIRE_DAYS <= 365`. |
| `CORS_ORIGINS` | Non-empty JSON array of explicit non-local `https://` bare origins (never `["*"]`, `http://`, localhost, or test hosts). |
| `SIWE_DOMAIN` / `SIWE_URI` | Non-local bare hostname (`SIWE_DOMAIN`) and matching `https://` URI (`SIWE_URI`); cross-consistent with allowlists and `CORS_ORIGINS`. |
| `SIWE_EXPIRE_MINUTES` / `SIWE_TRUSTED_DOMAINS` / `SIWE_TRUSTED_ORIGINS` | Integer `1..60` (`5` default) and non-empty allowlists containing `SIWE_DOMAIN` and `SIWE_URI` with no wildcards or localhost/test hosts. |
| `CHAIN_ID` | `11155111` (Sepolia). Local Anvil `31337` is rejected in `staging`/`production`/`prod`. |
| `SEPOLIA_WEB3_RPC_URL` | Non-empty `https://` Sepolia RPC URL without template placeholders; credentials are redacted automatically in HTTP responses and startup logs. |
| `SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS` | Non-zero deployed Sepolia V3 address populated after verified `DeployV3.s.sol` run; rejects Anvil V1/V2/V3 defaults (`0x5FbDB...`, `0xe7f17...`, `0x9fE467...`) and any configured `ANVIL_*` deployment collision. |
| `SEPOLIA_USDC_CONTRACT_ADDRESS` | Must equal official Circle Sepolia USDC (`0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238`, case-insensitive checksum-safe). |
| `SEPOLIA_TREASURY_ADDRESS` | Non-zero, non-Anvil treasury address matching on-chain `V3.treasury()` (or matching explicit non-Anvil `TREASURY_ADDRESS`). Never Anvil account #4 (`0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65`). |
| `PLATFORM_FEE_BPS` | Integer `0..500` (`250` default) matching on-chain `V3.feeBps()`. |
| `ESCROW_CONTRACT_ABI_PATH` / `ESCROW_V3_CONTRACT_ABI_PATH` | Strictly resolved (no unrelated fallback substitution) and validated against compiled **V1** and **V3** function/event signatures. *(Runtime `load_contract_abi()`, `load_v2_contract_abi()`, and `load_v3_contract_abi()` enforce V1/V2/V3 contract signature identity respectively.)* |

### Required for `contracts/script/DeployV3.s.sol` Execution
| Variable | Notes & Constraints |
| --- | --- |
| `INITIAL_OWNER` | Non-zero deployer address (`== signer`). |
| `ARBITRATOR` | Non-zero immutable arbitrator address. |
| `TREASURY` | Non-zero, non-Anvil protocol treasury address. |
| `PLATFORM_FEE_BPS` | `0..500`. |
| `USDC_TOKEN` | Non-zero contract address with deployed bytecode on Sepolia. |
| Signer | Foundry keystore/hardware signer (`--account <NAME>`) **or** ephemeral `PRIVATE_KEY` (`!= 0`). |

### Optional / Runtime Tuning / Sepolia Legacy & Local Variables
- **Optional Sepolia Token & Legacy Overrides:** `SEPOLIA_USDT_CONTRACT_ADDRESS` (must be distinct from `SEPOLIA_USDC_CONTRACT_ADDRESS` if set), `SEPOLIA_ESCROW_CONTRACT_ADDRESS` (V1), and `SEPOLIA_ESCROW_V2_CONTRACT_ADDRESS` (V2). Leave V1/V2 unset unless explicitly deployed; Anvil defaults never substitute on Sepolia.
- **Generic Overrides & Operational Tuning:** `ESCROW_CONTRACT_ADDRESS`, `ESCROW_V2_CONTRACT_ADDRESS`, `ESCROW_V3_CONTRACT_ADDRESS`, `TREASURY_ADDRESS`, `WEB3_RPC_URL`, `SEPOLIA_PARITY_CACHE_TTL_SECONDS` (`0` recommended), `TOKEN_VERIFICATION_TTL_SECONDS` (`300` default), `LOG_LEVEL` (`INFO` default). When set on Sepolia, generic `ESCROW_*` / `TREASURY_ADDRESS` overrides must not conflict with `SEPOLIA_*` or point to Anvil defaults.
- **Local Anvil-Only Variables (ignored for Sepolia `11155111`; forbidden as Sepolia V3 collisions):** `ANVIL_WEB3_RPC_URL`, `ANVIL_ESCROW_CONTRACT_ADDRESS`, `ANVIL_ESCROW_V2_CONTRACT_ADDRESS`, `ANVIL_ESCROW_V3_CONTRACT_ADDRESS`, `ANVIL_USDC_CONTRACT_ADDRESS`, `ANVIL_USDT_CONTRACT_ADDRESS`, `ANVIL_TREASURY_ADDRESS`.

---

## C. Pre-Deployment Checks

Run these checks **without echoing secrets** to stdout/logs:

```powershell
# 1. Verify Git baseline & formatting
git status --short
git diff --check
Push-Location contracts
forge fmt --check src/CipherTradeEscrowV3.sol test/CipherTradeEscrowV3.t.sol src/mocks/MockUSDT.sol script/DeployV3.s.sol test/MockUSDT.t.sol test/DeployV3.t.sol
forge build
forge test --summary
Pop-Location

# 2. Backend targeted Sepolia & V3 tests
Push-Location backend
.\.venv\Scripts\python.exe -m pytest tests/test_sepolia_config_hardening.py tests/test_token_registry.py tests/test_v3_deal_identity_and_consent.py -q
Pop-Location
```

```powershell
# 3. Validate Sepolia config, RPC chain ID, token code/decimals, and treasury parity WITHOUT printing secrets
# Runs from `backend/` so `get_settings()` loads `backend/.env` when present alongside exported shell variables.
# Exported shell env required for DeployV3.s.sol: SEPOLIA_WEB3_RPC_URL, INITIAL_OWNER, ARBITRATOR, TREASURY, PLATFORM_FEE_BPS, USDC_TOKEN.
# Backend settings required (via `backend/.env` or shell env): SEPOLIA_TREASURY_ADDRESS (or non-Anvil TREASURY_ADDRESS), SEPOLIA_WEB3_RPC_URL, PLATFORM_FEE_BPS.
Push-Location backend
.\.venv\Scripts\python.exe -c "
import os
from web3 import Web3
from app.config import get_settings
from app.core.blockchain import sanitize_rpc_url, resolve_v3_treasury_address, resolve_v3_platform_fee_bps

settings = get_settings()
rpc = os.environ.get('SEPOLIA_WEB3_RPC_URL') or settings.sepolia_web3_rpc_url
assert rpc, 'SEPOLIA_WEB3_RPC_URL is not configured in environment or backend/.env'
print('Sanitized RPC:', sanitize_rpc_url(rpc))
w3 = Web3(Web3.HTTPProvider(rpc))
assert w3.is_connected(), 'RPC connection failed'
assert w3.eth.chain_id == 11155111, f'Unexpected chain_id: {w3.eth.chain_id}'

usdc = Web3.to_checksum_address(os.environ['USDC_TOKEN'])
code = w3.eth.get_code(usdc)
assert code and len(code) > 0, 'USDC_TOKEN has no bytecode on chain 11155111'
dec = w3.eth.contract(address=usdc, abi=[{'constant':True,'inputs':[],'name':'decimals','outputs':[{'name':'','type':'uint8'}],'stateMutability':'view','type':'function'}]).functions.decimals().call()
assert dec == 6, f'Expected USDC decimals == 6, got {dec}'

treasury = resolve_v3_treasury_address(11155111)
deploy_treasury = Web3.to_checksum_address(os.environ['TREASURY'])
assert treasury == deploy_treasury, f'Backend treasury {treasury} != DeployV3 TREASURY {deploy_treasury}'
fee = resolve_v3_platform_fee_bps()
assert fee == int(os.environ['PLATFORM_FEE_BPS']), f'Backend fee {fee} != DeployV3 PLATFORM_FEE_BPS'
print('Pre-flight OK: chain_id=11155111, USDC decimals=6, treasury=', treasury, 'fee_bps=', fee)
"
Pop-Location
```

Confirm deployer address equals `INITIAL_OWNER` before signing (`cast wallet address --account <KEYSTORE_NAME>` == `$env:INITIAL_OWNER`).

---

## D. Deployment Procedure (`DeployV3.s.sol`)

> **Operator Action Only:** Do not run broadcast commands automatically during unapproved code phases. Set variables only in the active shell/secret wrapper.

1. **Dry-Run Simulation (No `--broadcast`):**
   ```powershell
   Push-Location contracts
   forge script script/DeployV3.s.sol:DeployV3Script `
     --rpc-url $env:SEPOLIA_WEB3_RPC_URL `
     --account <DEPLOYER_KEYSTORE_NAME> `
     --sender $env:INITIAL_OWNER
   Pop-Location
   ```
   Confirm simulation exits `0`, prints deployed `v3Contract`, `mockUsdtContract`, `usdcAllowed = true`, `usdtAllowed = true`, and passes `_verifyPostDeployState()`.

2. **Controlled Broadcast (Operator Approved):**
   Add `--broadcast` (and optional `--verify` with Etherscan key) to the exact command above.

3. **Post-Deploy Read-Only Verification:**
   Record the emitted addresses from the script summary (`v3Contract`, `mockUsdtContract`) and verify independently via `cast call` against `$env:SEPOLIA_WEB3_RPC_URL`:
   - `cast call <V3_ADDR> "owner()(address)"` == `INITIAL_OWNER`
   - `cast call <V3_ADDR> "pendingOwner()(address)"` == `NEW_OWNER` (if set)
   - `cast call <V3_ADDR> "arbitrator()(address)"` == `ARBITRATOR`
   - `cast call <V3_ADDR> "treasury()(address)"` == `TREASURY`
   - `cast call <V3_ADDR> "feeBps()(uint256)"` == `PLATFORM_FEE_BPS`
   - `cast call <V3_ADDR> "isTokenAllowed(address)(bool)" 0x0000000000000000000000000000000000000000` == `true`
   - `cast call <V3_ADDR> "isTokenAllowed(address)(bool)" <USDC_ADDR>` == `true`
   - `cast call <V3_ADDR> "isTokenAllowed(address)(bool)" <USDT_ADDR>` == `true`
   - `cast call <USDT_ADDR> "decimals()(uint8)"` == `6` and `symbol()(string)` == `"USDT"`

4. **Backend Synchronization:**
   Populate `SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS`, `SEPOLIA_USDC_CONTRACT_ADDRESS`, `SEPOLIA_USDT_CONTRACT_ADDRESS`, `SEPOLIA_TREASURY_ADDRESS`, `PLATFORM_FEE_BPS`, and `CHAIN_ID=11155111` in the target secret store / `.env`, restart the backend, and verify `/api/v1/escrow/contract-info` returns sanitized `"rpc_url"`, `"chain_id": 11155111`, and exact `v3_address`.

---

## E. `Ownable2Step` Ownership Handoff

When `NEW_OWNER` was configured at deploy time (or via a subsequent `transferOwnership(newOwner)`):

1. Confirm pending nomination: `cast call <V3_ADDR> "pendingOwner()(address)"` equals intended multisig/cold `NEW_OWNER`.
2. From the **new owner** account/multisig, execute `acceptOwnership()` on `<V3_ADDR>` (`cast send <V3_ADDR> "acceptOwnership()" ...` or multisig TX). (Repeat for `MockUSDT` if ownership transfer of test minting rights is also desired.)
3. Verify post-handoff invariants on-chain:
   - `cast call <V3_ADDR> "owner()(address)"` == `<NEW_OWNER>`
   - `cast call <V3_ADDR> "pendingOwner()(address)"` == `0x0000000000000000000000000000000000000000`
   - Confirm `treasury()`, `feeBps()`, and `isTokenAllowed(...)` for ETH, USDC, and USDT remain unchanged and `TokenRegistry.verify_all_configured_tokens(11155111)` succeeds.

---

## F. Safe Key Rotation Procedure

Applies to **RPC provider credentials**, **deployment signer keys**, and **backend runtime secrets (`SECRET_KEY`, DB credentials)**:

1. **Generate Replacement:** Provision a new API key in the RPC provider dashboard, generate a new 32-byte hex `SECRET_KEY` (`python -c "import secrets; print(secrets.token_hex(32))"`), or create a new encrypted Foundry keystore (`cast wallet new ...`).
2. **Stage in Secret Store:** Update `SEPOLIA_WEB3_RPC_URL` / `SECRET_KEY` / `DATABASE_URL` in the protected secret manager or target runtime `.env` **without echoing secrets to terminal history or logs**.
3. **Validate Before Cutover:** Verify the replacement RPC endpoint connects on `chain_id == 11155111` and verify `sanitize_rpc_url()` returns `[REDACTED]` markers cleanly for any credential segments/params.
4. **Reload Intended Service:** Restart only the target backend worker/process cleanly so `get_settings()` picks up the rotated values and clears parity/token caches.
5. **Verify Live Redaction & Connectivity:** Inspect sanitized `/api/v1/escrow/contract-info` and `check_blockchain_health()` responses and verify logs show zero credential substrings.
6. **Revoke & Confirm Old Key Invalidated:** Revoke/delete the old provider API key or deployer allowance; confirm a read probe using the revoked credential fails (401/403) and that application error handling scrubs the rejected URL cleanly.
7. **Audit Trail:** Record rotation date, operator identity, and key identifier/fingerprint (never the secret value) in the operational log.

---

## G. Rollback & Incident Response

On-chain smart contract deployments (`CipherTradeEscrowV3`, `MockUSDT`) are **immutable** once mined — they cannot be erased or "rolled back" in place. Handle failures carefully:

- **Pre-Broadcast / Simulation Failure:** Fix environment variables or script parameters; no on-chain state changed.
- **Broadcast Submitted, Verification or Post-Deploy Check Fails:** Do **not** blindly redeploy a second copy until inspecting the tx hash / receipt on Sepolia (`cast receipt <TX_HASH>`) to prevent orphaned deployments. If contract constructor/state is valid and only Etherscan verification failed, re-run verification only.
- **Wrong Token Allowlisted:** Call `setTokenAllowed(wrongToken, false)` and `setTokenAllowed(correctToken, true)` from the active `owner()` (`DeployV3` / `Ownable2Step` owner). Existing funded deals on delisted tokens can still settle/refund safely; update `SEPOLIA_USDC_CONTRACT_ADDRESS` / `SEPOLIA_USDT_CONTRACT_ADDRESS` only after backend cache refresh (`refresh_registry()`).
- **Treasury or Fee Parity Failure:** Either update backend `SEPOLIA_TREASURY_ADDRESS` / `PLATFORM_FEE_BPS` to match intended on-chain state or call `setTreasury(...)` / `setFeeBps(...)` from `owner()` (note existing registered/funded deals retain their snapshotted terms). Until parity matches, backend fail-closed guards block new Sepolia V3 consent/deal creation (`verify_v3_onchain_treasury_and_fee_parity()`).
- **Incomplete Ownership Handoff:** Re-issue `transferOwnership(correctNewOwner)` from current `owner()` if an incorrect `pendingOwner` was nominated, or accept via `NEW_OWNER.acceptOwnership()`. Keep initial deployer key secure until `owner() == NEW_OWNER` is verified.
- **RPC Credential Leak Suspected:** **Immediately revoke** the exposed provider key at the vendor dashboard, follow Section F (rotate + reload + verify scrubbing), and check API/server logs for exposure scope.

---

## H. Explicit No-Go Conditions

**Do NOT execute a controlled Sepolia rehearsal (and treat public production cutover as strictly blocked) if ANY condition below holds:**

1. Any required Sepolia env var (`SEPOLIA_WEB3_RPC_URL`, `SEPOLIA_TREASURY_ADDRESS`, `SEPOLIA_USDC_CONTRACT_ADDRESS`, `INITIAL_OWNER`, `ARBITRATOR`, `PLATFORM_FEE_BPS`) is missing, blank, or placeholder (`CHANGE_ME...`).
2. `SEPOLIA_WEB3_RPC_URL` resolves to localhost, Anvil, or returns `chain_id != 11155111`.
3. Configured `USDC_TOKEN` / `USDT_TOKEN` lacks bytecode on Sepolia or reports `decimals() != 6`.
4. On-chain `V3.treasury()` / `V3.feeBps()` parity check fails or `SEPOLIA_TREASURY_ADDRESS` equals Anvil account #4 (`0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65`).
5. Deployment signer address does not match `INITIAL_OWNER` or uses `FOUNDRY_DEFAULT_SENDER`.
6. Target environment PostgreSQL schema & baseline migrations have not been verified against PostgreSQL on the rehearsal host.
7. Any log line or HTTP error detail exposes raw RPC provider credentials or query/path tokens.
8. Ownership transfer / incident response owner is unassigned, or frontend/operator scope for V3 flows (`G-01`) vs. backend-only rehearsal has not been explicitly bounded and signed off.
9. *(Public Production Only)* `G-01` (Frontend V3 UI integration) and external security sign-off remain incomplete. (Note: `G-05` fail-closed startup configuration validation enforces strong `SECRET_KEY`, `DEBUG=false`, valid `postgresql+asyncpg://` `DATABASE_URL` credentials (`>= 12` chars decoded), HTTPS `CORS_ORIGINS`/`SIWE_*`, `CHAIN_ID != 31337`, V1/V3 ABI signature identity, and non-Anvil Sepolia config automatically whenever `ENVIRONMENT` is `staging`, `production`, or `prod`.)
