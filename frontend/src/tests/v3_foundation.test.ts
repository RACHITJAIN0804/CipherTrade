import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {
  Contract,
  Interface,
  Wallet,
  getAddress,
  keccak256,
  toUtf8Bytes,
  verifyTypedData,
  type JsonRpcSigner,
} from 'ethers';
import {
  ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
  ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
  ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
  CHAIN_ID_ANVIL,
  CHAIN_ID_SEPOLIA,
  ESCROW_V3_ABI,
  ZERO_ADDRESS,
  getConfiguredDefaultChainId,
  resolveConfiguredContractAddress,
  resolveEscrowContractConfig,
  validateEscrowEnvironment,
  type EnvSource,
} from '../config/contracts.ts';
import {
  ETH_SENTINEL_ADDRESS,
  UINT256_MAX_STR,
  UNIX_TIMESTAMP_MAX,
  UNIX_TIMESTAMP_MAX_STR,
  computeV3FeeBreakdown,
  formatTokenUnitsExact,
  parseExactUint256,
  parseTokenAmountToBaseUnits,
  parseUnixTimestamp,
  serializeWithBigIntStrings,
} from '../utils/numeric.ts';
import {
  formatExplorerTxUrl,
  getNetworkDisplayName,
  switchOrAddEthereumChain,
  validateSiweChallengeMessage,
} from '../utils/wallet.ts';
import {
  V3_AGREEMENT_CONSENT_FIELDS,
  V3_DEADLINE_EXTENSION_FIELDS,
  buildEscrowDealDisplayModel,
  confirmAmendmentRegistration,
  confirmDeadlineExtension,
  getAgreementHistory,
  getAmendmentRegistrationPayload,
  getContractFundingPayload,
  getDeadlineExtensionPayload,
  listEscrowTokens,
  normalizeEscrowTransaction,
  proposeAmendment,
  requestAmendmentChallenge,
  requestDeadlineExtensionChallenge,
  validateAndPrepareConsentChallenge,
  verifyAmendmentConsent,
  verifyDeadlineExtensionConsent,
  type ConsentChallengeResponse,
} from '../services/escrowService.ts';
import {
  ensureErc20AllowanceWithUsdtReset,
  formatContractError,
  fundEscrowDealWithConsent,
  fundRegisteredDealV3,
  inspectErc20FundingReadiness,
  type ContractFundingPayload,
} from '../services/contractService.ts';
import { apiClient } from '../services/api.ts';

describe('Phase 6.2.2.3.10.29: Frontend V3 Escrow Integration Foundation', () => {
  const BUYER_PK = '0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d';
  const BUYER_ADDR = '0x70997970C51812dc3A010C7d01b50e0d17dc79C8';
  const SELLER_ADDR = '0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC';
  const TREASURY_ADDR = '0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266';
  const USDC_ADDR = '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48';
  const V3_ANVIL_ADDR = '0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0';
  const V3_SEPOLIA_ADDR = '0xCf7Ed3AccA5a467e9e704C703E8D87F634fB0Fc9';

  const TEST_ENV: EnvSource = {
    VITE_CHAIN_ID: '31337',
    VITE_ESCROW_V2_CONTRACT_ADDRESS: '0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512',
    VITE_ESCROW_V3_CONTRACT_ADDRESS: V3_ANVIL_ADDR,
    VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: V3_SEPOLIA_ADDR,
  };

  describe('1. Clean Environment & Production Configuration Validation', () => {
    it('isolates Anvil and Sepolia V3 addresses without cross-chain leaks', () => {
      const anvil = resolveEscrowContractConfig('v3', CHAIN_ID_ANVIL, TEST_ENV);
      const sepolia = resolveEscrowContractConfig('v3', CHAIN_ID_SEPOLIA, TEST_ENV);
      assert.equal(anvil.address, V3_ANVIL_ADDR);
      assert.equal(sepolia.address, V3_SEPOLIA_ADDR);
      assert.equal(resolveConfiguredContractAddress('v1', CHAIN_ID_SEPOLIA, TEST_ENV), '');
    });

    it('fails cleanly when mandatory production config or V3 address is missing', () => {
      assert.throws(
        () => getConfiguredDefaultChainId({ PROD: true }),
        /Missing mandatory VITE_CHAIN_ID configuration in production build/
      );
      assert.throws(
        () => validateEscrowEnvironment({ PROD: true, VITE_CHAIN_ID: '11155111' }),
        /Missing mandatory V3 escrow configuration for primary chain 11155111/
      );
      const validProd = validateEscrowEnvironment({
        PROD: true,
        VITE_CHAIN_ID: '11155111',
        VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: V3_SEPOLIA_ADDR,
      });
      assert.equal(validProd.defaultChainId, CHAIN_ID_SEPOLIA);
      assert.deepEqual(validProd.configuredV3Chains, [CHAIN_ID_SEPOLIA]);
    });

    it('rejects known and configured Anvil addresses, mixed-case Anvil addresses, and invalid/zero Sepolia addresses without V1/V2 fallback', () => {
      const mixedCaseV3 =
        '0x9fe46736679D2d9A65F0992f2272De9f3C7fA6e0';
      for (const anvilAddr of [
        ANVIL_DEFAULT_V1_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V2_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V3_CONTRACT_ADDRESS,
        ANVIL_DEFAULT_V3_CONTRACT_ADDRESS.toLowerCase(),
        mixedCaseV3,
      ]) {
        assert.throws(
          () =>
            resolveEscrowContractConfig('v3', CHAIN_ID_SEPOLIA, {
              VITE_CHAIN_ID: '11155111',
              VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: anvilAddr,
            }),
          /Anvil deployment address/
        );
        assert.throws(
          () =>
            validateEscrowEnvironment({
              PROD: true,
              VITE_CHAIN_ID: '11155111',
              VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: anvilAddr,
            }),
          /Anvil deployment address/
        );
      }

      // Configured custom Anvil V3 address must also fail if reused on Sepolia
      assert.throws(
        () =>
          validateEscrowEnvironment({
            VITE_CHAIN_ID: '31337',
            VITE_ANVIL_ESCROW_V3_CONTRACT_ADDRESS: V3_SEPOLIA_ADDR,
            VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: V3_SEPOLIA_ADDR,
          }),
        /Anvil deployment address/
      );

      // Missing, malformed, or zero Sepolia addresses fail without falling back to V1/V2
      for (const badAddr of ['not-an-address', ZERO_ADDRESS]) {
        assert.throws(
          () =>
            resolveEscrowContractConfig('v3', CHAIN_ID_SEPOLIA, {
              VITE_CHAIN_ID: '11155111',
              VITE_SEPOLIA_ESCROW_CONTRACT_ADDRESS: '0x4444444444444444444444444444444444444444',
              VITE_SEPOLIA_ESCROW_V2_CONTRACT_ADDRESS: '0x5555555555555555555555555555555555555555',
              VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: badAddr,
            }),
          /Invalid Sepolia|zero address/
        );
      }
      assert.throws(
        () =>
          resolveEscrowContractConfig('v3', CHAIN_ID_SEPOLIA, {
            VITE_CHAIN_ID: '11155111',
            VITE_SEPOLIA_ESCROW_CONTRACT_ADDRESS: '0x4444444444444444444444444444444444444444',
            VITE_SEPOLIA_ESCROW_V2_CONTRACT_ADDRESS: '0x5555555555555555555555555555555555555555',
          }),
        /CipherTradeEscrowV3 contract address is not configured for Ethereum Sepolia/
      );

      // Wrong-chain and Anvil 31337 local development behavior preserved
      const anvilCfg = resolveEscrowContractConfig('v3', CHAIN_ID_ANVIL, TEST_ENV);
      assert.equal(anvilCfg.address, V3_ANVIL_ADDR);
      assert.equal(anvilCfg.chainId, CHAIN_ID_ANVIL);
      assert.throws(
        () => resolveEscrowContractConfig('v3', 1, TEST_ENV),
        /Unsupported chain ID "1"/
      );
    });
  });

  describe('2. V3 Transaction Serialization & Display Models', () => {
    it('preserves all 9 V3 fields, nullable legacy fields, and exact base-unit strings across round trips', () => {
      const largeUsdcUnits = '9007199254740993123456';
      const rawApiItem = {
        id: '11111111-1111-1111-1111-111111111111',
        offer_id: '22222222-2222-2222-2222-222222222222',
        buyer_id: '33333333-3333-3333-3333-333333333333',
        seller_id: '44444444-4444-4444-4444-444444444444',
        chain_deal_id: null,
        fund_tx_hash: null,
        amount_eth: 9007199254.740993,
        chain_id: CHAIN_ID_SEPOLIA,
        token_address: USDC_ADDR,
        token_symbol: 'USDC',
        token_decimals: 6,
        amount_base_units: largeUsdcUnits,
        fee_bps: 250,
        treasury_address: TREASURY_ADDR,
        agreement_version: 2,
        previous_agreement_hash: '0x' + 'aa'.repeat(32),
        deadline_ts: 1850000000,
        agreement_hash: null,
        on_chain_state: null,
        contract_address: V3_SEPOLIA_ADDR,
        contract_version: 'v3',
        created_at: '2026-12-08T10:00:00Z',
        updated_at: '2026-12-08T10:00:00Z',
      };

      const normalized = normalizeEscrowTransaction(rawApiItem);
      assert.equal(normalized.chain_deal_id, null);
      assert.equal(normalized.fund_tx_hash, null);
      assert.equal(normalized.agreement_hash, null);
      assert.equal(normalized.on_chain_state, null);
      assert.equal(normalized.chain_id, CHAIN_ID_SEPOLIA);
      assert.equal(normalized.token_address, USDC_ADDR);
      assert.equal(normalized.token_symbol, 'USDC');
      assert.equal(normalized.token_decimals, 6);
      assert.equal(normalized.amount_base_units, largeUsdcUnits);
      assert.equal(normalized.fee_bps, 250);
      assert.equal(normalized.treasury_address, TREASURY_ADDR);
      assert.equal(normalized.agreement_version, 2);
      assert.equal(normalized.previous_agreement_hash, '0x' + 'aa'.repeat(32));

      const display = buildEscrowDealDisplayModel(normalized);
      assert.equal(display.amountBaseUnits, largeUsdcUnits);
      assert.equal(display.formattedAmount, '9007199254740993.123456 USDC');
      assert.equal(display.formattedFeePercent, '2.5%');
      // Verify BigInt exact math instead of Number
      const breakdown = computeV3FeeBreakdown(largeUsdcUnits, 250, 6);
      assert.equal(breakdown.feeBaseUnits, (BigInt(largeUsdcUnits) * 250n) / 10000n);
      assert.equal(breakdown.netSellerBaseUnits + breakdown.feeBaseUnits, BigInt(largeUsdcUnits));
    });
  });

  describe('3. BigInt-Safe Numeric, Uint256, Unix Timestamp, and EIP-712 Validation', () => {
    it('accepts boundary uint256 values above Number.MAX_SAFE_INTEGER through UINT256_MAX', () => {
      assert.equal(parseExactUint256('9007199254740991', 'amount'), 9007199254740991n);
      assert.equal(parseExactUint256('9007199254740992', 'amount'), 9007199254740992n);
      assert.equal(
        parseExactUint256('1234567890123456789012345678901234567890', 'amount'),
        1234567890123456789012345678901234567890n
      );
      assert.equal(parseExactUint256(UINT256_MAX_STR, 'amount'), BigInt(UINT256_MAX_STR));
      assert.equal(parseUnixTimestamp(UNIX_TIMESTAMP_MAX_STR, 'deadline'), UNIX_TIMESTAMP_MAX);
      assert.equal(serializeWithBigIntStrings({ a: 9007199254740993n }), '{"a":"9007199254740993"}');
    });

    it('rejects booleans, floats, NaN, Infinity, scientific notation, negatives, and out-of-range values', () => {
      const badInputs: unknown[] = [
        -1,
        '-1',
        1.5,
        '1.5',
        true,
        false,
        Number.NaN,
        Number.POSITIVE_INFINITY,
        '1e8',
        ' 100 ',
        '01',
        '+100',
        9007199254740992, // unsafe raw JS number
        (BigInt(UINT256_MAX_STR) + 1n).toString(),
      ];
      for (const bad of badInputs) {
        assert.throws(() => parseExactUint256(bad, 'testField'));
      }
      assert.throws(() => parseUnixTimestamp((UNIX_TIMESTAMP_MAX + 1n).toString(), 'deadline'));
    });

    it('validates and signs real V3 16-field AgreementConsent and 11-field DeadlineExtension EIP-712 payloads above MAX_SAFE_INTEGER', async () => {
      const buyerWallet = new Wallet(BUYER_PK);
      const futureDl = Math.floor(Date.now() / 1000) + 7200;
      const consentDl = Math.floor(Date.now() / 1000) + 600;
      const unsafeAmountStr = '9007199254740992000123'; // > MAX_SAFE_INTEGER

      const v3Challenge: ConsentChallengeResponse = {
        domain: {
          name: 'CipherTrade',
          version: '3',
          chainId: CHAIN_ID_SEPOLIA,
          verifyingContract: V3_SEPOLIA_ADDR,
        },
        types: { AgreementConsent: [...V3_AGREEMENT_CONSENT_FIELDS] },
        primary_type: 'AgreementConsent',
        message: {
          agreementHash: '0x' + '11'.repeat(32),
          previousAgreementHash: '0x' + '00'.repeat(32),
          agreementVersion: 1,
          offerId: 'offer-v3-1',
          dealId: 'deal-v3-1',
          buyer: BUYER_ADDR,
          seller: SELLER_ADDR,
          token: ETH_SENTINEL_ADDRESS,
          amount: unsafeAmountStr,
          feeBps: 250,
          treasury: TREASURY_ADDR,
          deliveryDeadline: futureDl,
          partyRole: 'buyer',
          signer: BUYER_ADDR,
          nonce: 'aa'.repeat(32),
          deadline: consentDl,
        },
        nonce: 'aa'.repeat(32),
        deadline: consentDl,
      };

      const prepared = validateAndPrepareConsentChallenge(
        v3Challenge,
        CHAIN_ID_SEPOLIA,
        V3_SEPOLIA_ADDR,
        { expectedChainId: CHAIN_ID_SEPOLIA, contractVersion: 'v3', envOverride: TEST_ENV }
      );
      assert.equal(prepared.message.amount, unsafeAmountStr);
      const sig = await buyerWallet.signTypedData(prepared.domain, prepared.types, prepared.message);
      const recovered = verifyTypedData(prepared.domain, prepared.types, prepared.message, sig);
      assert.equal(getAddress(recovered), BUYER_ADDR);

      // Reject tampered scientific notation amount BEFORE signing
      assert.throws(() =>
        validateAndPrepareConsentChallenge(
          {
            ...v3Challenge,
            message: { ...v3Challenge.message, amount: '1e18' },
          },
          CHAIN_ID_SEPOLIA,
          V3_SEPOLIA_ADDR,
          { expectedChainId: CHAIN_ID_SEPOLIA, contractVersion: 'v3', envOverride: TEST_ENV }
        )
      );

      // DeadlineExtension 11-field signing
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
          chainDealId: 1,
          dealUuidHash: keccak256(toUtf8Bytes('deal-v3-1')),
          agreementHash: '0x' + '22'.repeat(32),
          buyer: BUYER_ADDR,
          seller: SELLER_ADDR,
          currentDeadline: futureDl,
          newDeadline: UNIX_TIMESTAMP_MAX_STR, // Extreme signed 64-bit bound as string
          partyRole: 'buyer',
          signer: BUYER_ADDR,
          nonce: 'bb'.repeat(32),
          deadline: consentDl,
        },
        nonce: 'bb'.repeat(32),
        deadline: consentDl,
      };

      const preparedExt = validateAndPrepareConsentChallenge(
        extChallenge,
        CHAIN_ID_ANVIL,
        V3_ANVIL_ADDR,
        { expectedChainId: CHAIN_ID_ANVIL, contractVersion: 'v3', envOverride: TEST_ENV }
      );
      const extSig = await buyerWallet.signTypedData(preparedExt.domain, preparedExt.types, preparedExt.message);
      const extRecovered = verifyTypedData(preparedExt.domain, preparedExt.types, preparedExt.message, extSig);
      assert.equal(getAddress(extRecovered), BUYER_ADDR);
    });
  });

  describe('4. Token Discovery & Exact Multi-Token Decimal Handling', () => {
    it('fetches GET /escrow/tokens with registry flags and preserves ETH/USDC/USDT decimals', async () => {
      const originalGet = apiClient.get;
      let capturedUrl = '';
      apiClient.get = (async (url: string) => {
        capturedUrl = url;
        return {
          data: {
            chain_id: CHAIN_ID_SEPOLIA,
            v3_contract_address: V3_SEPOLIA_ADDR,
            tokens: [
              {
                chain_id: CHAIN_ID_SEPOLIA,
                token_address: ETH_SENTINEL_ADDRESS,
                symbol: 'ETH',
                name: 'Ether',
                decimals: 18,
                token_type: 'native',
                is_native: true,
                is_enabled: true,
                operator_funding_permitted: true,
                on_chain_allowed: true,
                is_funding_permitted: true,
                can_fund: true,
                trust_level: 'native',
                verification_failure_reason: null,
                verified_at: null,
              },
              {
                chain_id: CHAIN_ID_SEPOLIA,
                token_address: USDC_ADDR,
                symbol: 'USDC',
                name: 'USD Coin',
                decimals: 6,
                token_type: 'erc20',
                is_native: false,
                is_enabled: true,
                operator_funding_permitted: true,
                on_chain_allowed: true,
                is_funding_permitted: true,
                can_fund: true,
                trust_level: 'verified',
                verification_failure_reason: null,
                verified_at: null,
              },
            ],
          },
        };
      }) as typeof apiClient.get;

      try {
        const res = await listEscrowTokens(CHAIN_ID_SEPOLIA);
        assert.equal(capturedUrl, '/escrow/tokens');
        assert.equal(res.chain_id, CHAIN_ID_SEPOLIA);
        assert.equal(res.tokens[0].token_address, ETH_SENTINEL_ADDRESS);
        assert.equal(res.tokens[1].decimals, 6);
      } finally {
        apiClient.get = originalGet;
      }

      const usdc = parseTokenAmountToBaseUnits('125.500001', 6);
      assert.equal(usdc.baseUnitsStr, '125500001');
      assert.equal(formatTokenUnitsExact(usdc.baseUnits, 6), '125.500001');
      assert.throws(() => parseTokenAmountToBaseUnits('1.1234567', 6), /exceeding token precision of 6 decimals/);
      assert.throws(() => parseTokenAmountToBaseUnits('0', 6), /strictly greater than zero/);
    });
  });

  describe('5. ERC-20 Allowance, USDT Zero-Reset Approval, V3 Funding & Custom Error Decoding', () => {
    it('detects existing nonzero allowance and confirms approve(0) BEFORE approve(required) for USDT', async () => {
      const approveCalls: bigint[] = [];
      const iface = new Interface([
        'function allowance(address,address) view returns (uint256)',
        'function balanceOf(address) view returns (uint256)',
        'function approve(address,uint256) returns (bool)',
      ]);
      const encoded50 = iface.encodeFunctionResult('allowance', [50_000_000n]);
      const encodedBal = iface.encodeFunctionResult('balanceOf', [200_000_000n]);

      const mockSigner = {
        provider: {
          getNetwork: async () => ({ chainId: BigInt(CHAIN_ID_ANVIL) }),
          getTransactionReceipt: async (hash: string) => ({
            status: 1,
            hash,
            blockNumber: 12,
            blockHash: '0x' + '1'.repeat(64),
            index: 0,
            from: BUYER_ADDR,
            to: USDC_ADDR,
            gasUsed: 50000n,
            cumulativeGasUsed: 50000n,
            gasPrice: 1000000000n,
            logsBloom: '0x',
            logs: [],
          }),
        },
        getAddress: async () => BUYER_ADDR,
        call: async (tx: { data?: string }) => {
          const data = tx.data || '';
          if (data.startsWith(iface.getFunction('allowance')!.selector)) return encoded50;
          if (data.startsWith(iface.getFunction('balanceOf')!.selector)) return encodedBal;
          return '0x';
        },
        sendTransaction: async (tx: { data?: string }) => {
          const decoded = iface.decodeFunctionData('approve', tx.data!);
          approveCalls.push(BigInt(decoded[1]));
          return {
            hash: '0x' + approveCalls.length.toString().repeat(64).slice(0, 64),
            wait: async () => ({ status: 1, hash: '0x' + '1'.repeat(64), blockNumber: 12 }),
          };
        },
      } as unknown as JsonRpcSigner;

      const readiness = await inspectErc20FundingReadiness(
        USDC_ADDR,
        BUYER_ADDR,
        V3_ANVIL_ADDR,
        '100000000',
        mockSigner
      );
      assert.equal(readiness.hasSufficientBalance, true);
      assert.equal(readiness.needsApproval, true);
      assert.equal(readiness.needsZeroReset, true);

      const result = await ensureErc20AllowanceWithUsdtReset({
        tokenAddress: USDC_ADDR,
        spenderAddress: V3_ANVIL_ADDR,
        requiredAmount: '100000000',
        signer: mockSigner,
        expectedChainId: CHAIN_ID_ANVIL,
      });

      assert.equal(result.approved, true);
      assert.deepEqual(approveCalls, [0n, 100_000_000n]);
      assert.ok(result.resetTxHash);
      assert.ok(result.approveTxHash);
    });

    it('dispatches V3 ERC-20 funding with zero native value and decodes V3 custom errors safely', async () => {
      const v3Iface = new Interface(ESCROW_V3_ABI);
      const sentValues: bigint[] = [];
      const dealFundedTopic = v3Iface.getEvent('DealFunded')!.topicHash;
      const encodedLog = v3Iface.encodeEventLog(v3Iface.getEvent('DealFunded')!, [
        7n,
        keccak256(toUtf8Bytes('deal-uuid-7')),
        BUYER_ADDR,
        SELLER_ADDR,
        USDC_ADDR,
        100_000_000n,
        250n,
        TREASURY_ADDR,
        BigInt(Math.floor(Date.now() / 1000) + 3600),
        '0x' + '33'.repeat(32),
        1n,
      ]);

      const mockSigner = {
        provider: {
          getNetwork: async () => ({ chainId: BigInt(CHAIN_ID_ANVIL) }),
          getTransactionReceipt: async (hash: string) => ({
            status: 1,
            hash,
            blockNumber: 20,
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
        estimateGas: async () => 250000n,
        sendTransaction: async (tx: { value?: bigint }) => {
          sentValues.push(BigInt(tx.value ?? 0n));
          return {
            hash: '0x' + 'a'.repeat(64),
            wait: async () => ({
              status: 1,
              hash: '0x' + 'a'.repeat(64),
              blockNumber: 20,
              gasUsed: 150000n,
              logs: [{ topics: [dealFundedTopic, ...encodedLog.topics.slice(1)], data: encodedLog.data }],
            }),
          };
        },
      } as unknown as JsonRpcSigner;

      const payload: ContractFundingPayload = {
        deal_id: 'deal-uuid-7',
        contract_address: V3_ANVIL_ADDR,
        contract_version: 'v3',
        agreement: {
          agreementHash: '0x' + '33'.repeat(32),
          previousAgreementHash: '0x' + '00'.repeat(32),
          agreementVersion: 1,
          offerId: 'offer-7',
          dealId: 'deal-uuid-7',
          buyer: BUYER_ADDR,
          seller: SELLER_ADDR,
          token: USDC_ADDR,
          amount: '100000000',
          feeBps: 250,
          treasury: TREASURY_ADDR,
          deliveryDeadline: Math.floor(Date.now() / 1000) + 3600,
        },
        buyerConsent: { nonce: '1'.repeat(64), deadline: Math.floor(Date.now() / 1000) + 600, signature: '0x' + 'aa'.repeat(65) },
        sellerConsent: { nonce: '2'.repeat(64), deadline: Math.floor(Date.now() / 1000) + 600, signature: '0x' + 'bb'.repeat(65) },
      };

      const res = await fundEscrowDealWithConsent(payload, mockSigner, undefined, {
        chainId: CHAIN_ID_ANVIL,
        tokenDecimals: 6,
        envOverride: TEST_ENV,
      });
      assert.equal(res.chainDealId, 7);
      assert.equal(sentValues[0], 0n);

      const regRes = await fundRegisteredDealV3({
        dealId: 'deal-uuid-7',
        contractAddress: V3_ANVIL_ADDR,
        chainId: CHAIN_ID_ANVIL,
        tokenAddress: USDC_ADDR,
        amountBaseUnits: '100000000',
        signer: mockSigner,
        envOverride: TEST_ENV,
      });
      assert.equal(regRes.chainDealId, 7);
      assert.equal(sentValues[1], 0n);

      // Encoded custom error + RPC credential scrubbing check
      const encodedErr = v3Iface.encodeErrorResult('TokenNotAllowed', [USDC_ADDR]);
      assert.match(formatContractError({ data: encodedErr }), /not allowlisted/);
      const scrubbed = formatContractError(new Error('failed connecting to https://eth-sepolia.g.alchemy.com/v2/SECRET_API_KEY_123'));
      assert.equal(scrubbed.includes('SECRET_API_KEY_123'), false);
    });
  });

  describe('6. Multi-Chain Wallet Switching, SIWE & API Lifecycle Integration', () => {
    it('handles Sepolia switching (with 4902 add-chain fallback), SIWE chain verification, and amendment/extension routes', async () => {
      const calls: string[] = [];
      await switchOrAddEthereumChain(
        {
          request: async <T = unknown>({ method }: { method: string; params?: unknown[] }): Promise<T> => {
            calls.push(method);
            if (method === 'wallet_switchEthereumChain') {
              const err = new Error('Unrecognized chain ID') as Error & { code: number };
              err.code = 4902;
              throw err;
            }
            return null as T;
          },
        },
        CHAIN_ID_SEPOLIA,
        TEST_ENV
      );
      assert.deepEqual(calls, ['wallet_switchEthereumChain', 'wallet_addEthereumChain']);
      assert.equal(getNetworkDisplayName(CHAIN_ID_SEPOLIA), 'Ethereum Sepolia (11155111)');
      assert.equal(
        formatExplorerTxUrl(CHAIN_ID_SEPOLIA, '0x' + '1'.repeat(64)),
        `https://sepolia.etherscan.io/tx/${'0x' + '1'.repeat(64)}`
      );

      const siweMsg = [
        'localhost wants you to sign in with your Ethereum account:',
        BUYER_ADDR,
        '',
        'URI: http://localhost:5173',
        'Version: 1',
        `Chain ID: ${CHAIN_ID_SEPOLIA}`,
        'Nonce: abc123',
      ].join('\n');
      assert.equal(validateSiweChallengeMessage(siweMsg, BUYER_ADDR, CHAIN_ID_SEPOLIA).chainId, CHAIN_ID_SEPOLIA);
      assert.throws(() => validateSiweChallengeMessage(siweMsg, BUYER_ADDR, CHAIN_ID_ANVIL));

      // Verify all V3 amendment, extension, and contract-payload API URLs
      const urls: string[] = [];
      const origGet = apiClient.get;
      const origPost = apiClient.post;
      apiClient.get = (async (u: string) => {
        urls.push(`GET ${u}`);
        return { data: {} };
      }) as typeof apiClient.get;
      apiClient.post = (async (u: string) => {
        urls.push(`POST ${u}`);
        return { data: {} };
      }) as typeof apiClient.post;

      try {
        await getContractFundingPayload('d1');
        await proposeAmendment('d1', { amount: '200' });
        await requestAmendmentChallenge('d1', 2);
        await verifyAmendmentConsent('d1', 2, { nonce: 'a'.repeat(64), signature: '0x' + 'b'.repeat(130) });
        await getAmendmentRegistrationPayload('d1', 2);
        await confirmAmendmentRegistration('d1', 2, '0x' + 'c'.repeat(64));
        await requestDeadlineExtensionChallenge('d1', 1900000000);
        await verifyDeadlineExtensionConsent('d1', { nonce: 'a'.repeat(64), signature: '0x' + 'b'.repeat(130) });
        await getDeadlineExtensionPayload('d1', 1900000000);
        await confirmDeadlineExtension('d1', 1900000000, '0x' + 'c'.repeat(64));
        await getAgreementHistory('d1');
      } finally {
        apiClient.get = origGet;
        apiClient.post = origPost;
      }

      assert.equal(urls[0], 'GET /escrow/deals/d1/contract-payload');
      assert.ok(urls.includes('POST /escrow/deals/d1/amendments/propose'));
      assert.ok(urls.includes('POST /escrow/deals/d1/deadline-extension/confirm'));
      assert.ok(urls.includes('GET /escrow/deals/d1/history'));

      // Regression check: ensure TransactionDetailModal contains no render-time setCurrentDeal call
      const modalSrc = fs.readFileSync('src/components/escrow/TransactionDetailModal.tsx', 'utf8');
      assert.equal(/if\s*\(\s*deal\s*&&\s*deal\.id\s*!==\s*currentDeal\?\.id\s*\)\s*\{\s*setCurrentDeal/.test(modalSrc), false);
    });
  });

  it('unused imports sanity reference for ethers Contract', () => {
    assert.equal(typeof Contract, 'function');
  });
});
