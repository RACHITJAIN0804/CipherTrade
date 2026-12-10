import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { execFileSync } from 'node:child_process';
import {
  Interface,
  Wallet,
  getAddress,
  keccak256,
  toUtf8Bytes,
  verifyTypedData,
  type JsonRpcSigner,
} from 'ethers';
import {
  CHAIN_ID_ANVIL,
  CHAIN_ID_SEPOLIA,
  ESCROW_V3_ABI,
  ZERO_ADDRESS,
  resolveAuthoritativeContractVersion,
  type EnvSource,
} from '../config/contracts.ts';
import {
  UNIX_TIMESTAMP_MAX_STR,
  formatUnixSecondsToDatetimeLocal,
  parseDatetimeLocalToUnixSeconds,
  parseDecimalToExactBackendFloat,
  parseExactUint256,
  parseSafeJsInt,
  parseUnixTimestamp,
} from '../utils/numeric.ts';
import {
  resolveAccountsChangedState,
  resolveChainChangedState,
} from '../utils/wallet.ts';
import {
  V3_AGREEMENT_CONSENT_FIELDS,
  V3_DEADLINE_EXTENSION_FIELDS,
  buildEscrowDealDisplayModel,
  confirmDeadlineExtension,
  evaluateTransactionModalSync,
  getDeadlineExtensionPayload,
  normalizeEscrowTransaction,
  requestDeadlineExtensionChallenge,
  resolveTrustedConsentDomain,
  validateAndPrepareConsentChallenge,
  validateConsentDomain,
  type ConsentChallengeResponse,
} from '../services/escrowService.ts';
import {
  assertTrustedV3ContractAddress,
  extendDeliveryDeadlineV3,
  fundRegisteredDealV3,
  registerAgreementAmendmentV3,
  type CommercialAgreementV3Payload,
} from '../services/contractService.ts';
import { apiClient } from '../services/api.ts';

describe('Phase 6.2.2.3.10.31: Frontend Security Boundary & Lifecycle Remediation', () => {
  const BUYER_PK = '0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d';
  const BUYER_ADDR = '0x70997970C51812dc3A010C7d01b50e0d17dc79C8';
  const SELLER_ADDR = '0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC';
  const TREASURY_ADDR = '0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266';
  const USDC_ADDR = '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48';
  const V1_ADDR = '0x5FbDB2315678afecb367f032d93F642f64180aa3';
  const V2_ANVIL_ADDR = '0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512';
  const V3_ANVIL_ADDR = '0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0';
  const V3_SEPOLIA_ADDR = '0xCf7Ed3AccA5a467e9e704C703E8D87F634fB0Fc9';
  const ATTACKER_ADDR = '0x1111111111111111111111111111111111111111';

  const FULL_ENV: EnvSource = {
    VITE_CHAIN_ID: '31337',
    VITE_ESCROW_CONTRACT_ADDRESS: V1_ADDR,
    VITE_ESCROW_V2_CONTRACT_ADDRESS: V2_ANVIL_ADDR,
    VITE_ESCROW_V3_CONTRACT_ADDRESS: V3_ANVIL_ADDR,
    VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: V3_SEPOLIA_ADDR,
  };

  const V2_ONLY_ANVIL_ENV: EnvSource = {
    VITE_CHAIN_ID: '31337',
    VITE_ESCROW_CONTRACT_ADDRESS: V1_ADDR,
    VITE_ESCROW_V2_CONTRACT_ADDRESS: V2_ANVIL_ADDR,
  };

  function makeV3Challenge(overrides: Partial<ConsentChallengeResponse> = {}): ConsentChallengeResponse {
    const futureDl = Math.floor(Date.now() / 1000) + 7200;
    const consentDl = Math.floor(Date.now() / 1000) + 600;
    return {
      domain: {
        name: 'CipherTrade',
        version: '3',
        chainId: CHAIN_ID_ANVIL,
        verifyingContract: V3_ANVIL_ADDR,
      },
      types: { AgreementConsent: [...V3_AGREEMENT_CONSENT_FIELDS] },
      primary_type: 'AgreementConsent',
      message: {
        agreementHash: '0x' + '11'.repeat(32),
        previousAgreementHash: '0x' + '00'.repeat(32),
        agreementVersion: 1,
        offerId: 'offer-1031',
        dealId: 'deal-1031',
        buyer: BUYER_ADDR,
        seller: SELLER_ADDR,
        token: USDC_ADDR,
        amount: '100000000',
        feeBps: 250,
        treasury: TREASURY_ADDR,
        deliveryDeadline: futureDl,
        partyRole: 'seller',
        signer: SELLER_ADDR,
        nonce: 'aa'.repeat(32),
        deadline: consentDl,
      },
      nonce: 'aa'.repeat(32),
      deadline: consentDl,
      ...overrides,
    };
  }

  describe('1. AUD-10.30-01: Trusted EIP-712 Verifying-Contract & Anti-Downgrade Boundary', () => {
    it('derives trusted expectations from deal + config and accepts valid V1, V2, and V3 domains', async () => {
      const v3Trust = resolveTrustedConsentDomain({
        contractVersion: 'v3',
        dealContractAddress: V3_SEPOLIA_ADDR,
        requireDealContractAddress: true,
        chainId: CHAIN_ID_SEPOLIA,
        currency: 'USDC',
        tokenAddress: USDC_ADDR,
        envOverride: FULL_ENV,
      });
      assert.equal(v3Trust.contractVersion, 'v3');
      assert.equal(v3Trust.expectedChainId, CHAIN_ID_SEPOLIA);
      assert.equal(v3Trust.expectedVerifyingContract, getAddress(V3_SEPOLIA_ADDR));

      const buyerWallet = new Wallet(BUYER_PK);
      const validV3 = makeV3Challenge({
        domain: {
          name: 'CipherTrade',
          version: '3',
          chainId: CHAIN_ID_SEPOLIA,
          verifyingContract: V3_SEPOLIA_ADDR,
        },
        message: {
          ...makeV3Challenge().message,
          partyRole: 'buyer',
          signer: BUYER_ADDR,
        },
      });
      const prepared = validateAndPrepareConsentChallenge(
        validV3,
        CHAIN_ID_SEPOLIA,
        v3Trust.expectedVerifyingContract,
        {
          expectedChainId: v3Trust.expectedChainId,
          contractVersion: v3Trust.contractVersion,
          requireExplicitVersion: true,
          requireConfiguredContract: true,
          expectedSigner: BUYER_ADDR,
          expectedOfferId: 'offer-1031',
          expectedDealId: 'deal-1031',
          expectedAgreementHash: '0x' + '11'.repeat(32),
          expectedAgreementVersion: 1,
          rejectExpired: true,
          envOverride: FULL_ENV,
        }
      );
      const sig = await buyerWallet.signTypedData(prepared.domain, prepared.types, prepared.message);
      assert.equal(
        getAddress(verifyTypedData(prepared.domain, prepared.types, prepared.message, sig)),
        BUYER_ADDR
      );

      // Valid V2 and V1 trusted domain derivations
      const v2Trust = resolveTrustedConsentDomain({
        contractVersion: 'v2',
        dealContractAddress: V2_ANVIL_ADDR,
        requireDealContractAddress: true,
        chainId: CHAIN_ID_ANVIL,
        currency: 'ETH',
        envOverride: V2_ONLY_ANVIL_ENV,
      });
      assert.doesNotThrow(() =>
        validateConsentDomain(
          { name: 'CipherTrade', version: '1', chainId: CHAIN_ID_ANVIL, verifyingContract: V2_ANVIL_ADDR },
          CHAIN_ID_ANVIL,
          v2Trust.expectedVerifyingContract,
          {
            expectedChainId: v2Trust.expectedChainId,
            contractVersion: v2Trust.contractVersion,
            requireExplicitVersion: true,
            requireConfiguredContract: true,
            envOverride: V2_ONLY_ANVIL_ENV,
          }
        )
      );

      const v1Trust = resolveTrustedConsentDomain({
        contractVersion: 'v1',
        dealContractAddress: V1_ADDR,
        requireDealContractAddress: true,
        chainId: CHAIN_ID_ANVIL,
        currency: 'ETH',
        envOverride: FULL_ENV,
      });
      assert.doesNotThrow(() =>
        validateConsentDomain(
          { name: 'CipherTrade', version: '1', chainId: CHAIN_ID_ANVIL, verifyingContract: V1_ADDR },
          CHAIN_ID_ANVIL,
          v1Trust.expectedVerifyingContract,
          {
            expectedChainId: v1Trust.expectedChainId,
            contractVersion: v1Trust.contractVersion,
            requireExplicitVersion: true,
            requireConfiguredContract: true,
            envOverride: FULL_ENV,
          }
        )
      );
    });

    it('rejects all 10 adversarial spoof/downgrade/missing-config domain cases', () => {
      const trustedAnvilV3 = resolveTrustedConsentDomain({
        contractVersion: 'v3',
        dealContractAddress: V3_ANVIL_ADDR,
        requireDealContractAddress: true,
        chainId: CHAIN_ID_ANVIL,
        currency: 'USDC',
        tokenAddress: USDC_ADDR,
        envOverride: FULL_ENV,
      });

      // 1. V3 deal with spoofed V1 (version: "1") challenge
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '1', chainId: CHAIN_ID_ANVIL, verifyingContract: V3_ANVIL_ADDR },
            CHAIN_ID_ANVIL,
            trustedAnvilV3.expectedVerifyingContract,
            { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: FULL_ENV }
          ),
        /Unsupported V3 consent domain version "1"/
      );

      // 2. V3 deal with V2 verifyingContract
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '3', chainId: CHAIN_ID_ANVIL, verifyingContract: V2_ANVIL_ADDR },
            CHAIN_ID_ANVIL,
            trustedAnvilV3.expectedVerifyingContract,
            { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: FULL_ENV }
          ),
        /does not match expected contract/
      );

      // 3. V3 deal with arbitrary verifyingContract
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '3', chainId: CHAIN_ID_ANVIL, verifyingContract: ATTACKER_ADDR },
            CHAIN_ID_ANVIL,
            trustedAnvilV3.expectedVerifyingContract,
            { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: FULL_ENV }
          ),
        /does not match expected contract/
      );

      // 4. V3 deal with wrong chain ID
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '3', chainId: CHAIN_ID_SEPOLIA, verifyingContract: V3_SEPOLIA_ADDR },
            CHAIN_ID_ANVIL,
            trustedAnvilV3.expectedVerifyingContract,
            { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: FULL_ENV }
          ),
        /does not match expected deal network/
      );

      // 5. V3 deal with wrong domain name
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'PhishingTrade', version: '3', chainId: CHAIN_ID_ANVIL, verifyingContract: V3_ANVIL_ADDR },
            CHAIN_ID_ANVIL,
            trustedAnvilV3.expectedVerifyingContract,
            { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: FULL_ENV }
          ),
        /Untrusted consent domain name/
      );

      // 6. V3 deal with wrong domain version
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '2', chainId: CHAIN_ID_ANVIL, verifyingContract: V3_ANVIL_ADDR },
            CHAIN_ID_ANVIL,
            trustedAnvilV3.expectedVerifyingContract,
            { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: FULL_ENV }
          ),
        /Unsupported V3 consent domain version/
      );

      // 7. Omitted/unknown contract version fails closed
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '1', chainId: CHAIN_ID_ANVIL, verifyingContract: ATTACKER_ADDR },
            CHAIN_ID_ANVIL,
            ATTACKER_ADDR,
            { expectedChainId: CHAIN_ID_ANVIL, requireExplicitVersion: true, envOverride: FULL_ENV }
          ),
        /Contract version is required/
      );
      assert.throws(
        () =>
          resolveTrustedConsentDomain({
            contractVersion: 'v4',
            chainId: CHAIN_ID_ANVIL,
            envOverride: FULL_ENV,
          }),
        /Unsupported persisted deal contract version/
      );

      // 8. Missing V3 configuration fails closed even when caller echoes verifyingContract (audit Case A & Case C)
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '3', chainId: CHAIN_ID_SEPOLIA, verifyingContract: ATTACKER_ADDR },
            CHAIN_ID_SEPOLIA,
            ATTACKER_ADDR,
            { expectedChainId: CHAIN_ID_SEPOLIA, envOverride: {} }
          ),
        /V3 escrow contract address is not configured/
      );
      assert.throws(
        () =>
          resolveTrustedConsentDomain({
            contractVersion: 'v3',
            dealContractAddress: V3_SEPOLIA_ADDR,
            chainId: CHAIN_ID_SEPOLIA,
            envOverride: {},
          }),
        /contract address is not configured/
      );

      // 9. Missing or malformed persisted deal contract address fails closed
      assert.throws(
        () =>
          resolveTrustedConsentDomain({
            contractVersion: 'v3',
            dealContractAddress: null,
            requireDealContractAddress: true,
            chainId: CHAIN_ID_ANVIL,
            envOverride: FULL_ENV,
          }),
        /missing contract_address/
      );
      assert.throws(
        () =>
          resolveTrustedConsentDomain({
            contractVersion: 'v3',
            dealContractAddress: 'not-an-address',
            requireDealContractAddress: true,
            chainId: CHAIN_ID_ANVIL,
            envOverride: FULL_ENV,
          }),
        /Invalid persisted deal contract address/
      );

      // 10. Server challenge matching itself/attacker conflicts with trusted metadata (audit Case B)
      assert.throws(
        () =>
          validateConsentDomain(
            { name: 'CipherTrade', version: '1', chainId: CHAIN_ID_ANVIL, verifyingContract: ATTACKER_ADDR },
            CHAIN_ID_ANVIL,
            ATTACKER_ADDR,
            { expectedChainId: CHAIN_ID_ANVIL, envOverride: V2_ONLY_ANVIL_ENV }
          ),
        /does not match configured escrow contract/
      );
    });

    it('verifies no UI consent caller passes challenge.domain.verifyingContract as expectation', () => {
      const files = [
        'src/pages/seller/SellerOffers.tsx',
        'src/components/escrow/FundEscrowModal.tsx',
        'src/components/escrow/TransactionDetailModal.tsx',
      ];
      for (const rel of files) {
        const src = fs.readFileSync(rel, 'utf8');
        assert.equal(
          src.includes('challenge.domain.verifyingContract'),
          false,
          `${rel} must never reference challenge.domain.verifyingContract as expected verifying contract`
        );
        assert.equal(
          src.includes('resolveTrustedConsentDomain'),
          true,
          `${rel} must use resolveTrustedConsentDomain`
        );
      }
    });
  });

  describe('2. AUD-10.30-02: Timezone-Safe datetime-local Handling Across Timezones & DST', () => {
    it('preserves exact Unix instant across UTC, UTC+05:30, UTC-08:00, and DST zones', () => {
      const zones = ['UTC', 'Asia/Kolkata', 'America/Los_Angeles', 'America/New_York'];
      // Cover midnight UTC, non-zero seconds, DST winter & summer instants
      const testInstants = [
        1850000000, // 2028-08-16T00:53:20Z (non-zero seconds + summer DST)
        1735689600, // 2025-01-01T00:00:00Z (midnight boundary)
        1767225540, // 2025-12-31T23:59:00Z (year rollover boundary)
        1773000045, // 2026-03-08 evening DST boundary with :45 seconds
      ];

      for (const tz of zones) {
        const script = `
          import assert from 'node:assert/strict';
          import { formatUnixSecondsToDatetimeLocal, parseDatetimeLocalToUnixSeconds } from './src/utils/numeric.ts';
          const instants = ${JSON.stringify(testInstants)};
          for (const ts of instants) {
            const localStr = formatUnixSecondsToDatetimeLocal(ts, 'deadline');
            assert.equal(localStr.endsWith('Z'), false);
            const roundTripped = parseDatetimeLocalToUnixSeconds(localStr, 'deadline');
            assert.equal(roundTripped, ts, 'Instant shifted in ' + '${tz}' + ': ' + localStr);
          }
        `;
        execFileSync(
          process.execPath,
          ['--experimental-strip-types', '--input-type=module', '-e', script],
          { env: { ...process.env, TZ: tz }, stdio: 'pipe' }
        );
      }
    });

    it('rejects invalid dates, DST gaps, trailing Z, and out-of-range timestamps', () => {
      assert.throws(() => parseDatetimeLocalToUnixSeconds('2026-02-31T12:00'), /invalid calendar date/);
      assert.throws(() => parseDatetimeLocalToUnixSeconds('2026-08-16T01:53Z'), /valid local date\/time/);
      assert.throws(() => parseDatetimeLocalToUnixSeconds('not-a-date'), /valid local date\/time/);
      assert.throws(() => formatUnixSecondsToDatetimeLocal(UNIX_TIMESTAMP_MAX_STR), /exceeds JavaScript Date/);
      assert.equal(parseUnixTimestamp(UNIX_TIMESTAMP_MAX_STR, 'dl').toString(), UNIX_TIMESTAMP_MAX_STR);

      // Nonexistent spring-forward local time in America/New_York (2026-03-08T02:30 skips 02:00 -> 03:00)
      const dstScript = `
        import assert from 'node:assert/strict';
        import { parseDatetimeLocalToUnixSeconds } from './src/utils/numeric.ts';
        assert.throws(() => parseDatetimeLocalToUnixSeconds('2026-03-08T02:30', 'dl'), /nonexistent DST/);
      `;
      execFileSync(
        process.execPath,
        ['--experimental-strip-types', '--input-type=module', '-e', dstScript],
        { env: { ...process.env, TZ: 'America/New_York' }, stdio: 'pipe' }
      );

      for (const rel of [
        'src/components/escrow/FundEscrowModal.tsx',
        'src/components/escrow/TransactionDetailModal.tsx',
      ]) {
        const src = fs.readFileSync(rel, 'utf8');
        assert.equal(src.includes('.toISOString().slice('), false, `${rel} must not use .toISOString().slice()`);
      }
    });
  });

  describe('3. AUD-10.30-03: TransactionDetailModal Lifecycle Sync & Extension Signer Validation', () => {
    function makeNormalizedDeal(overrides: Record<string, unknown> = {}) {
      return normalizeEscrowTransaction({
        id: 'deal-a',
        offer_id: 'offer-a',
        buyer_id: 'buyer-1',
        seller_id: 'seller-1',
        chain_deal_id: 7,
        fund_tx_hash: '0x' + 'ab'.repeat(32),
        amount_eth: 100,
        chain_id: CHAIN_ID_ANVIL,
        token_address: USDC_ADDR,
        token_symbol: 'USDC',
        token_decimals: 6,
        amount_base_units: '100000000',
        fee_bps: 250,
        treasury_address: TREASURY_ADDR,
        agreement_version: 1,
        previous_agreement_hash: '0x' + '00'.repeat(32),
        deadline_ts: 1850000000,
        agreement_hash: '0x' + '11'.repeat(32),
        on_chain_state: 'FUNDED',
        contract_address: V3_ANVIL_ADDR,
        contract_version: 'v3',
        created_at: '2026-12-08T00:00:00Z',
        updated_at: '2026-12-08T00:00:00Z',
        ...overrides,
      });
    }

    it('refreshes clock on modal reopen, preserves tab/success on same-deal refresh, and resets on deal change', () => {
      const dealA = makeNormalizedDeal();
      const dealARefreshed = makeNormalizedDeal({ deadline_ts: 1850086400 });
      const dealB = makeNormalizedDeal({ id: 'deal-b', offer_id: 'offer-b' });

      // Initial open
      const p1 = evaluateTransactionModalSync(
        { wasOpen: false, prevDealId: null, prevDeadlineExact: null },
        true,
        dealA
      );
      assert.equal(p1.mode, 'open_or_deal_changed');
      assert.equal(p1.refreshClock, true);
      assert.equal(p1.resetTabAndMessages, true);
      assert.equal(p1.updateDefaultDeadlines, true);

      // Same-deal refresh while open (onDealUpdated after extension/amendment/sync)
      const p2 = evaluateTransactionModalSync(p1.nextState, true, dealARefreshed);
      assert.equal(p2.mode, 'same_deal_refresh');
      assert.equal(p2.resetTabAndMessages, false); // activeTab & actionSuccess preserved!
      assert.equal(p2.refreshClock, true);
      assert.equal(p2.updateDefaultDeadlines, true);

      // Close then reopen on the same deal -> refreshes clock & resets UI
      const pClosed = evaluateTransactionModalSync(p2.nextState, false, dealARefreshed);
      assert.equal(pClosed.mode, 'closed');
      const pReopen = evaluateTransactionModalSync(pClosed.nextState, true, dealARefreshed);
      assert.equal(pReopen.mode, 'open_or_deal_changed');
      assert.equal(pReopen.refreshClock, true);
      assert.equal(pReopen.resetTabAndMessages, true);

      // Switch to different deal ID -> resets tab & messages
      const pSwitch = evaluateTransactionModalSync(pReopen.nextState, true, dealB);
      assert.equal(pSwitch.mode, 'open_or_deal_changed');
      assert.equal(pSwitch.resetTabAndMessages, true);
    });

    it('rejects wrong signer, wrong chain, expired extension challenge before signing', () => {
      const now = Math.floor(Date.now() / 1000);
      const extChallenge: ConsentChallengeResponse = {
        domain: {
          name: 'CipherTrade',
          version: '3',
          chainId: CHAIN_ID_ANVIL,
          verifyingContract: V3_ANVIL_ADDR,
        },
        types: { DeadlineExtension: [...V3_DEADLINE_EXTENSION_FIELDS] },
        primary_type: 'DeadlineExtension',
        message: {
          chainDealId: 7,
          dealUuidHash: keccak256(toUtf8Bytes('deal-a')),
          agreementHash: '0x' + '11'.repeat(32),
          buyer: BUYER_ADDR,
          seller: SELLER_ADDR,
          currentDeadline: 1850000000,
          newDeadline: 1850086400,
          partyRole: 'buyer',
          signer: BUYER_ADDR,
          nonce: 'bb'.repeat(32),
          deadline: now + 600,
          offerId: 'offer-a',
          dealId: 'deal-a',
        },
        nonce: 'bb'.repeat(32),
        deadline: now + 600,
      };

      // Correct signer passes
      assert.doesNotThrow(() =>
        validateAndPrepareConsentChallenge(extChallenge, CHAIN_ID_ANVIL, V3_ANVIL_ADDR, {
          expectedChainId: CHAIN_ID_ANVIL,
          contractVersion: 'v3',
          expectedSigner: BUYER_ADDR,
          expectedChainDealId: 7,
          rejectExpired: true,
          envOverride: FULL_ENV,
        })
      );

      // Wrong / swapped signer rejected before signTypedData
      assert.throws(
        () =>
          validateAndPrepareConsentChallenge(extChallenge, CHAIN_ID_ANVIL, V3_ANVIL_ADDR, {
            expectedChainId: CHAIN_ID_ANVIL,
            contractVersion: 'v3',
            expectedSigner: SELLER_ADDR,
            envOverride: FULL_ENV,
          }),
        /does not match active wallet/
      );

      // Wrong chain rejected
      assert.throws(
        () =>
          validateAndPrepareConsentChallenge(extChallenge, CHAIN_ID_SEPOLIA, V3_ANVIL_ADDR, {
            expectedChainId: CHAIN_ID_ANVIL,
            contractVersion: 'v3',
            expectedSigner: BUYER_ADDR,
            envOverride: FULL_ENV,
          }),
        /does not match challenge escrow network/
      );

      // Expired challenge rejected
      assert.throws(
        () =>
          validateAndPrepareConsentChallenge(
            {
              ...extChallenge,
              message: { ...extChallenge.message, deadline: now - 10 },
            },
            CHAIN_ID_ANVIL,
            V3_ANVIL_ADDR,
            {
              expectedChainId: CHAIN_ID_ANVIL,
              contractVersion: 'v3',
              expectedSigner: BUYER_ADDR,
              rejectExpired: true,
              nowSeconds: now,
              envOverride: FULL_ENV,
            }
          ),
        /has expired/
      );

      // Verify TransactionDetailModal wires [open, deal] & validates signer in handleSignDeadlineExtension
      const modalSrc = fs.readFileSync('src/components/escrow/TransactionDetailModal.tsx', 'utf8');
      assert.equal(modalSrc.includes('}, [open, deal]);'), true);
      assert.equal(modalSrc.includes('expectedSigner: signerBefore'), true);
      assert.equal(modalSrc.includes('postSignAddr.toLowerCase() !== signerBefore.toLowerCase()'), true);
    });
  });

  describe('4. AUD-10.30-04: Safe Numeric Bounds & V3 Configured Contract Cross-Checks', () => {
    it('preserves > MAX_SAFE_INTEGER identifiers/deadlines as exact strings and rejects unsafe JS Numbers & overflows', async () => {
      // Exact safe boundary accepted
      assert.equal(parseSafeJsInt(String(Number.MAX_SAFE_INTEGER), 'id'), Number.MAX_SAFE_INTEGER);
      assert.equal(parseExactUint256('9007199254740992', 'id'), 9007199254740992n);
      assert.equal(parseUnixTimestamp(UNIX_TIMESTAMP_MAX_STR, 'dl').toString(), UNIX_TIMESTAMP_MAX_STR);

      // Reject > MAX_SAFE_INTEGER in parseSafeJsInt and unsafe raw JS numbers in parseExactUint256
      assert.throws(() => parseSafeJsInt('9007199254740992', 'id'), /exceeds JavaScript Number\.MAX_SAFE_INTEGER/);
      assert.throws(() => parseExactUint256(9007199254740992, 'id'), /exceeds JavaScript Number\.MAX_SAFE_INTEGER/);
      assert.throws(() => parseUnixTimestamp('9223372036854775808', 'dl'), /exceeds maximum allowed bound/);
      for (const bad of ['-1', '1.5', '1e8', '', null, undefined, true]) {
        assert.throws(() => parseExactUint256(bad, 'id'));
      }

      // normalizeEscrowTransaction preserves exact strings without silent rounding/overflow
      const normalized = normalizeEscrowTransaction({
        id: 'd-large',
        offer_id: 'o-large',
        buyer_id: 'b-1',
        seller_id: 's-1',
        chain_deal_id: '9007199254740993',
        fund_tx_hash: null,
        amount_eth: 1,
        deadline_ts: UNIX_TIMESTAMP_MAX_STR,
        agreement_hash: null,
        on_chain_state: null,
        contract_address: V3_ANVIL_ADDR,
        contract_version: 'v3',
        created_at: '2026-12-08T00:00:00Z',
        updated_at: '2026-12-08T00:00:00Z',
      });
      assert.equal(normalized.chain_deal_id, null); // Never silently rounded!
      assert.equal(normalized.chain_deal_id_exact, '9007199254740993');
      assert.equal(normalized.deadline_ts, null); // Never silently rounded to 9223372036854776000!
      assert.equal(normalized.deadline_ts_exact, UNIX_TIMESTAMP_MAX_STR);

      const display = buildEscrowDealDisplayModel(normalized);
      assert.equal(display.chainDealIdExact, '9007199254740993');
      assert.equal(display.deadlineTsExact, UNIX_TIMESTAMP_MAX_STR);

      // Deadline extension API helpers preserve UNIX_TIMESTAMP_MAX string without Number() overflow
      const sentBodies: unknown[] = [];
      const sentParams: unknown[] = [];
      const origPost = apiClient.post;
      const origGet = apiClient.get;
      apiClient.post = (async (_url: string, body?: unknown, cfg?: { params?: unknown }) => {
        sentBodies.push(body ?? null);
        sentParams.push(cfg?.params ?? null);
        return { data: {} };
      }) as typeof apiClient.post;
      apiClient.get = (async (_url: string, cfg?: { params?: unknown }) => {
        sentParams.push(cfg?.params ?? null);
        return { data: {} };
      }) as typeof apiClient.get;

      try {
        await requestDeadlineExtensionChallenge('d-large', UNIX_TIMESTAMP_MAX_STR);
        await getDeadlineExtensionPayload('d-large', UNIX_TIMESTAMP_MAX_STR);
        await confirmDeadlineExtension('d-large', UNIX_TIMESTAMP_MAX_STR, '0x' + 'a'.repeat(64));
        assert.equal((sentBodies[0] as { new_deadline: string }).new_deadline, UNIX_TIMESTAMP_MAX_STR);
        assert.equal((sentParams[1] as { new_deadline: string }).new_deadline, UNIX_TIMESTAMP_MAX_STR);
        assert.equal((sentParams[2] as { new_deadline: string }).new_deadline, UNIX_TIMESTAMP_MAX_STR);
      } finally {
        apiClient.post = origPost;
        apiClient.get = origGet;
      }

      // 2^63 rejected before API call
      await assert.rejects(() => requestDeadlineExtensionChallenge('d-large', '9223372036854775808'));
    });

    it('enforces configured V3 address cross-checks before any transaction submission', async () => {
      let txSendCount = 0;
      const v3Iface = new Interface(ESCROW_V3_ABI);
      const dealFundedTopic = v3Iface.getEvent('DealFunded')!.topicHash;
      const encodedLog = v3Iface.encodeEventLog(v3Iface.getEvent('DealFunded')!, [
        9n,
        keccak256(toUtf8Bytes('deal-1')),
        BUYER_ADDR,
        SELLER_ADDR,
        USDC_ADDR,
        100_000_000n,
        250n,
        TREASURY_ADDR,
        BigInt(Math.floor(Date.now() / 1000) + 3600),
        '0x' + '33'.repeat(32),
        2n,
      ]);

      const mockSigner = {
        provider: {
          getNetwork: async () => ({ chainId: BigInt(CHAIN_ID_ANVIL) }),
          getTransactionReceipt: async (hash: string) => ({
            status: 1,
            hash,
            blockNumber: 5,
            blockHash: '0x' + '2'.repeat(64),
            index: 0,
            from: BUYER_ADDR,
            to: V3_ANVIL_ADDR,
            gasUsed: 150000n,
            cumulativeGasUsed: 150000n,
            gasPrice: 1000000000n,
            logsBloom: '0x',
            logs: [{ topics: [dealFundedTopic, ...encodedLog.topics.slice(1)], data: encodedLog.data }],
          }),
        },
        getAddress: async () => BUYER_ADDR,
        estimateGas: async () => 200000n,
        sendTransaction: async () => {
          txSendCount += 1;
          return {
            hash: '0x' + 'd'.repeat(64),
            wait: async () => ({
              status: 1,
              hash: '0x' + 'd'.repeat(64),
              blockNumber: 5,
              logs: [{ topics: [dealFundedTopic, ...encodedLog.topics.slice(1)], data: encodedLog.data }],
            }),
          };
        },
      } as unknown as JsonRpcSigner;

      const agPayload: CommercialAgreementV3Payload = {
        agreementHash: '0x' + '44'.repeat(32),
        previousAgreementHash: '0x' + '33'.repeat(32),
        agreementVersion: 2,
        offerId: 'offer-1',
        dealId: 'deal-1',
        buyer: BUYER_ADDR,
        seller: SELLER_ADDR,
        token: USDC_ADDR,
        amount: '100000000',
        feeBps: 250,
        treasury: TREASURY_ADDR,
        deliveryDeadline: Math.floor(Date.now() / 1000) + 7200,
      };
      const proofA = { nonce: '1'.repeat(64), deadline: Math.floor(Date.now() / 1000) + 600, signature: '0x' + 'aa'.repeat(65) };
      const proofB = { nonce: '2'.repeat(64), deadline: Math.floor(Date.now() / 1000) + 600, signature: '0x' + 'bb'.repeat(65) };

      const badTargets: Array<{ addr: string; chain: number; env: EnvSource }> = [
        { addr: ATTACKER_ADDR, chain: CHAIN_ID_ANVIL, env: FULL_ENV }, // wrong address
        { addr: V3_ANVIL_ADDR, chain: 1, env: FULL_ENV }, // unsupported chain
        { addr: V3_ANVIL_ADDR, chain: CHAIN_ID_ANVIL, env: {} }, // missing V3 configuration
        { addr: 'not-an-address', chain: CHAIN_ID_ANVIL, env: FULL_ENV }, // invalid address
        { addr: ZERO_ADDRESS, chain: CHAIN_ID_ANVIL, env: FULL_ENV }, // zero address
        { addr: V2_ANVIL_ADDR, chain: CHAIN_ID_ANVIL, env: FULL_ENV }, // V2 address for V3 deal
        { addr: V3_ANVIL_ADDR, chain: CHAIN_ID_SEPOLIA, env: FULL_ENV }, // Anvil V3 under Sepolia config
      ];

      for (const bad of badTargets) {
        assert.throws(() => assertTrustedV3ContractAddress(bad.addr, bad.chain, bad.env));

        await assert.rejects(() =>
          fundRegisteredDealV3({
            dealId: 'deal-1',
            contractAddress: bad.addr,
            chainId: bad.chain,
            tokenAddress: USDC_ADDR,
            amountBaseUnits: '100000000',
            signer: mockSigner,
            envOverride: bad.env,
          })
        );

        await assert.rejects(() =>
          registerAgreementAmendmentV3({
            agreement: agPayload,
            buyerConsent: proofA,
            sellerConsent: proofB,
            contractAddress: bad.addr,
            chainId: bad.chain,
            signer: mockSigner,
            envOverride: bad.env,
          })
        );

        await assert.rejects(() =>
          extendDeliveryDeadlineV3({
            chainDealId: 9,
            newDeadline: Math.floor(Date.now() / 1000) + 86400,
            buyerProof: proofA,
            sellerProof: proofB,
            contractAddress: bad.addr,
            chainId: bad.chain,
            signer: mockSigner,
            envOverride: bad.env,
          })
        );
      }

      // Zero on-chain transactions were submitted during all 21 rejection tests
      assert.equal(txSendCount, 0);

      // Valid configured V3 calls succeed cleanly across all 3 functions
      await fundRegisteredDealV3({
        dealId: 'deal-1',
        contractAddress: V3_ANVIL_ADDR,
        chainId: CHAIN_ID_ANVIL,
        tokenAddress: USDC_ADDR,
        amountBaseUnits: '100000000',
        signer: mockSigner,
        envOverride: FULL_ENV,
      });
      await registerAgreementAmendmentV3({
        agreement: agPayload,
        buyerConsent: proofA,
        sellerConsent: proofB,
        contractAddress: V3_ANVIL_ADDR,
        chainId: CHAIN_ID_ANVIL,
        signer: mockSigner,
        envOverride: FULL_ENV,
      });
      await extendDeliveryDeadlineV3({
        chainDealId: 9,
        newDeadline: Math.floor(Date.now() / 1000) + 86400,
        buyerProof: proofA,
        sellerProof: proofB,
        contractAddress: V3_ANVIL_ADDR,
        chainId: CHAIN_ID_ANVIL,
        signer: mockSigner,
        envOverride: FULL_ENV,
      });
      assert.equal(txSendCount, 3);
    });
  });

  describe('5. AUD-10.30-05: Marketplace Precision, V2/V3 Version Selection, Funding Controls & Wallet State', () => {
    it('validates marketplace decimal-to-float precision and rejects silent float64 rounding loss', () => {
      const okEth = parseDecimalToExactBackendFloat('0.0000001', 18);
      assert.equal(okEth.numericValue, 1e-7);
      assert.equal(okEth.baseUnitsStr, '100000000000');

      const okUsdc = parseDecimalToExactBackendFloat('125.500001', 6);
      assert.equal(okUsdc.numericValue, 125.500001);
      assert.equal(okUsdc.baseUnitsStr, '125500001');

      assert.throws(() => parseDecimalToExactBackendFloat('-5', 6), /positive decimal value/);
      assert.throws(() => parseDecimalToExactBackendFloat('0.123456789012345678', 18), /loses sub-unit precision/);
      assert.throws(() => parseDecimalToExactBackendFloat('1.1234567', 6), /exceeding token precision/);
    });

    it('resolves authoritative V2 vs V3 contract versions cleanly without naive tokenInfo heuristics', () => {
      // V2-only Anvil where /escrow/tokens returns ETH with v3_contract_address: null -> must select 'v2'!
      assert.equal(
        resolveAuthoritativeContractVersion({
          currency: 'ETH',
          chainId: CHAIN_ID_ANVIL,
          tokenRegistryV3Address: null,
          hasTokenRegistryResponse: true,
          envOverride: V2_ONLY_ANVIL_ENV,
        }),
        'v2'
      );

      // ETH, USDC, USDT on V3-configured Anvil and Sepolia -> 'v3'
      assert.equal(
        resolveAuthoritativeContractVersion({
          currency: 'ETH',
          chainId: CHAIN_ID_ANVIL,
          tokenRegistryV3Address: V3_ANVIL_ADDR,
          hasTokenRegistryResponse: true,
          envOverride: FULL_ENV,
        }),
        'v3'
      );
      assert.equal(
        resolveAuthoritativeContractVersion({
          currency: 'USDC',
          tokenAddress: USDC_ADDR,
          chainId: CHAIN_ID_SEPOLIA,
          tokenRegistryV3Address: V3_SEPOLIA_ADDR,
          hasTokenRegistryResponse: true,
          envOverride: FULL_ENV,
        }),
        'v3'
      );
      assert.equal(
        resolveAuthoritativeContractVersion({
          currency: 'USDT',
          tokenAddress: USDC_ADDR,
          chainId: CHAIN_ID_ANVIL,
          envOverride: FULL_ENV,
        }),
        'v3'
      );

      // Missing V3 configuration for ERC-20 fails closed (never falls back to V2 or V1)
      assert.throws(
        () =>
          resolveAuthoritativeContractVersion({
            currency: 'USDC',
            tokenAddress: USDC_ADDR,
            chainId: CHAIN_ID_ANVIL,
            envOverride: V2_ONLY_ANVIL_ENV,
          }),
        /requires CipherTradeEscrowV3, which is not configured/
      );

      // Inconsistent persisted V2 deal with ERC-20 token fails closed
      assert.throws(
        () =>
          resolveAuthoritativeContractVersion({
            currency: 'USDT',
            tokenAddress: USDC_ADDR,
            dealContractVersion: 'v2',
            chainId: CHAIN_ID_ANVIL,
            envOverride: FULL_ENV,
          }),
        /requires V3 escrow/
      );

      // Inconsistent local V3 vs backend V2-only registry fails closed
      assert.throws(
        () =>
          resolveAuthoritativeContractVersion({
            currency: 'ETH',
            chainId: CHAIN_ID_ANVIL,
            tokenRegistryV3Address: null,
            hasTokenRegistryResponse: true,
            envOverride: FULL_ENV,
          }),
        /Configuration mismatch/
      );
    });

    it('ensures no unlinked manual funding trigger opens empty FundEscrowModal and wallet transitions clear stale errors', () => {
      const buyerTxSrc = fs.readFileSync('src/pages/buyer/BuyerTransactions.tsx', 'utf8');
      const buyerOffersSrc = fs.readFileSync('src/pages/buyer/BuyerOffers.tsx', 'utf8');
      const fundModalSrc = fs.readFileSync('src/components/escrow/FundEscrowModal.tsx', 'utf8');

      assert.equal(buyerTxSrc.includes('setFundModalOpen(true)'), false);
      assert.equal(buyerOffersSrc.includes('handleOpenManualFund'), false);
      assert.equal(fundModalSrc.includes('hasFundingTarget'), true);

      // Wallet transitions: account switch clears errors; unsupported chain sets error; recovery clears error
      const acctSwitch = resolveAccountsChangedState([SELLER_ADDR], CHAIN_ID_SEPOLIA);
      assert.equal(acctSwitch.shouldDisconnect, false);
      assert.equal(acctSwitch.account, SELLER_ADDR);
      assert.equal(acctSwitch.walletError, null);
      assert.equal(acctSwitch.walletVerificationError, null);

      const disconnected = resolveAccountsChangedState([], CHAIN_ID_ANVIL);
      assert.equal(disconnected.shouldDisconnect, true);

      const unsupported = resolveChainChangedState('0x1', BUYER_ADDR, FULL_ENV);
      assert.equal(unsupported.chainId, 1);
      assert.match(unsupported.walletError ?? '', /Unsupported network \(1\)/);
      assert.equal(unsupported.walletVerificationError, null);

      const recovered = resolveChainChangedState('0xaa36a7', BUYER_ADDR, FULL_ENV);
      assert.equal(recovered.chainId, CHAIN_ID_SEPOLIA);
      assert.equal(recovered.walletError, null);
      assert.equal(recovered.walletVerificationError, null);
    });
  });
});
