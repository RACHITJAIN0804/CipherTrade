import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { getAddress, type ContractRunner, type JsonRpcSigner } from 'ethers';
import {
  CHAIN_ID_ANVIL,
  CHAIN_ID_SEPOLIA,
  ESCROW_CONTRACT_ADDRESS,
  type EnvSource,
} from '../config/contracts.ts';
import {
  resolveLifecycleContract,
  confirmDeliveryOnChain,
  cancelExpiredOnChain,
  withdrawPaymentOnChain,
  refundBuyerOnChain,
  raiseDisputeOnChain,
  resolveDisputeOnChain,
} from '../services/contractService.ts';

describe('Phase 5E.4.2 + Phase 6.2.2.3.10.29: Frontend V1/V2/V3 Lifecycle Contract Routing', () => {
  const V1_ADDR = getAddress(ESCROW_CONTRACT_ADDRESS);
  const V2_ADDR = getAddress('0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512');
  const V3_ANVIL_ADDR = getAddress('0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0');
  const V3_SEPOLIA_ADDR = getAddress('0xCf7Ed3AccA5a467e9e704C703E8D87F634fB0Fc9');

  const CONFIGURED_ENV: EnvSource = {
    VITE_CHAIN_ID: '31337',
    VITE_ESCROW_V2_CONTRACT_ADDRESS: V2_ADDR,
    VITE_ESCROW_V3_CONTRACT_ADDRESS: V3_ANVIL_ADDR,
    VITE_SEPOLIA_ESCROW_V3_CONTRACT_ADDRESS: V3_SEPOLIA_ADDR,
  };

  const mockRunner: ContractRunner = {
    provider: null,
  };

  function createMockSigner(
    chainId: bigint = 31337n,
    onCall?: (targetAddress: string, method: string, args: unknown[]) => void
  ): JsonRpcSigner {
    const signer = {
      provider: {
        getNetwork: async () => ({ chainId, name: chainId === 11155111n ? 'sepolia' : 'anvil' }),
        getTransactionReceipt: async (hash: string) => ({
          status: 1,
          hash,
          blockNumber: 10,
          blockHash: '0x' + '1'.repeat(64),
          index: 0,
          from: '0x70997970C51812dc3A010C7d01b50e0d17dc79C8',
          to: V1_ADDR,
          gasUsed: 21000n,
          cumulativeGasUsed: 21000n,
          gasPrice: 1000000000n,
          logsBloom: '0x',
          logs: [],
        }),
      },
      getAddress: async () => '0x70997970C51812dc3A010C7d01b50e0d17dc79C8',
      estimateGas: async () => 100000n,
      sendTransaction: async (txRequest: { to?: string }) => {
        const targetAddress = txRequest.to ? getAddress(txRequest.to) : '';
        onCall?.(targetAddress, 'sendTransaction', [txRequest]);
        return {
          hash: '0x' + 'f'.repeat(64),
          wait: async () => ({
            status: 1,
            hash: '0x' + 'f'.repeat(64),
            blockNumber: 10,
          }),
        };
      },
      call: async () => '0x',
    } as unknown as JsonRpcSigner;
    return signer;
  }

  describe('1. Contract Identity Validation and Rejection Rules', () => {
    it('should reject missing contract identity (null or undefined)', () => {
      assert.throws(
        () => resolveLifecycleContract(mockRunner, null, { envOverride: CONFIGURED_ENV }),
        /Missing contract identity for escrow deal/
      );
      assert.throws(
        () => resolveLifecycleContract(mockRunner, undefined, { envOverride: CONFIGURED_ENV }),
        /Missing contract identity for escrow deal/
      );
    });

    it('should reject empty contract identity object or whitespace strings', () => {
      assert.throws(
        () => resolveLifecycleContract(mockRunner, {}, { envOverride: CONFIGURED_ENV }),
        /Missing contract identity for escrow deal/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_address: null, contract_version: null },
            { envOverride: CONFIGURED_ENV }
          ),
        /Missing contract identity for escrow deal/
      );
      assert.throws(
        () => resolveLifecycleContract(mockRunner, '', { envOverride: CONFIGURED_ENV }),
        /Missing contract identity for escrow deal/
      );
      assert.throws(
        () => resolveLifecycleContract(mockRunner, '   ', { envOverride: CONFIGURED_ENV }),
        /Missing contract identity for escrow deal/
      );
    });

    it('should reject unsupported contract versions', () => {
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v0', contract_address: V1_ADDR },
            { envOverride: CONFIGURED_ENV }
          ),
        /Unsupported contract version: "v0"/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v4', contract_address: V3_ANVIL_ADDR },
            { envOverride: CONFIGURED_ENV }
          ),
        /Unsupported contract version: "v4"/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'unknown' },
            { envOverride: CONFIGURED_ENV }
          ),
        /Unsupported contract version: "unknown"/
      );
    });

    it('should reject malformed contract addresses', () => {
      assert.throws(
        () => resolveLifecycleContract(mockRunner, 'not-an-address', { envOverride: CONFIGURED_ENV }),
        /Malformed contract address: "not-an-address"/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_address: '0x123', contract_version: 'v2' },
            { envOverride: CONFIGURED_ENV }
          ),
        /Malformed contract address: "0x123"/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_address: '0x123', contract_version: 'v3' },
            { envOverride: CONFIGURED_ENV }
          ),
        /Malformed contract address: "0x123"/
      );
    });

    it('should reject V2/V3 deals with missing contract_address', () => {
      assert.throws(
        () => resolveLifecycleContract(mockRunner, { contract_version: 'v2' }, { envOverride: CONFIGURED_ENV }),
        /Missing contract address for V2 deal/
      );
      assert.throws(
        () => resolveLifecycleContract(mockRunner, { contract_version: 'v3' }, { envOverride: CONFIGURED_ENV }),
        /Missing contract address for V3 deal/
      );
    });

    it('should fail explicitly when V2 or V3 is not configured in a clean environment (no V1 fallback)', () => {
      const cleanEnv: EnvSource = {};
      assert.throws(
        () => resolveLifecycleContract(mockRunner, { contract_version: 'v2', contract_address: V2_ADDR }, { envOverride: cleanEnv }),
        /CipherTradeEscrowV2 address is not configured/
      );
      assert.throws(
        () => resolveLifecycleContract(mockRunner, { contract_version: 'v3', contract_address: V3_ANVIL_ADDR }, { envOverride: cleanEnv }),
        /CipherTradeEscrowV3 address is not configured/
      );
    });

    it('should reject cross-version address confusion (no silent fallback)', () => {
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v2', contract_address: V1_ADDR },
            { envOverride: CONFIGURED_ENV }
          ),
        /Contract identity mismatch: V2 deal cannot target the V1 contract address/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v3', contract_address: V1_ADDR },
            { envOverride: CONFIGURED_ENV }
          ),
        /Contract identity mismatch: V3 deal cannot target the V1 contract address/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v3', contract_address: V2_ADDR },
            { envOverride: CONFIGURED_ENV }
          ),
        /Contract identity mismatch: V3 deal cannot target the V2 contract address/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v1', contract_address: V2_ADDR },
            { envOverride: CONFIGURED_ENV }
          ),
        /Contract identity mismatch: V1 deal cannot target the V2 contract address/
      );
    });

    it('should reject chain mismatches between deal identity and active network', () => {
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v3', contract_address: V3_SEPOLIA_ADDR, chain_id: CHAIN_ID_SEPOLIA },
            { chainId: CHAIN_ID_ANVIL, envOverride: CONFIGURED_ENV }
          ),
        /Chain mismatch: deal expects chain 11155111, but caller requested chain 31337/
      );
      assert.throws(
        () =>
          resolveLifecycleContract(
            mockRunner,
            { contract_version: 'v3', contract_address: V3_ANVIL_ADDR, chain_id: CHAIN_ID_SEPOLIA },
            { envOverride: CONFIGURED_ENV }
          ),
        /V3 contract address mismatch/
      );
    });
  });

  describe('2. Contract Routing & ABI Verification (V1, V2, and V3)', () => {
    it('should route V1 deal to V1 contract address with V1 ABI', () => {
      const resolved = resolveLifecycleContract(
        mockRunner,
        { contract_version: 'v1', contract_address: V1_ADDR },
        { envOverride: CONFIGURED_ENV }
      );
      assert.equal(resolved.version, 'v1');
      assert.equal(resolved.address.toLowerCase(), V1_ADDR.toLowerCase());
      assert.ok(resolved.contract.interface.hasFunction('fundDeal'));
      assert.equal(resolved.contract.interface.hasFunction('fundDealWithConsent'), false);
    });

    it('should route V2 deal to V2 contract address with V2 ABI', () => {
      const resolved = resolveLifecycleContract(
        mockRunner,
        { contract_version: 'v2', contract_address: V2_ADDR },
        { envOverride: CONFIGURED_ENV }
      );
      assert.equal(resolved.version, 'v2');
      assert.equal(resolved.address.toLowerCase(), V2_ADDR.toLowerCase());
      assert.ok(resolved.contract.interface.hasFunction('fundDealWithConsent'));
      assert.equal(resolved.contract.interface.hasFunction('extendDeliveryDeadline'), false);
    });

    it('should route V3 deal on Anvil and Sepolia with V3 ABI', () => {
      const resolvedAnvil = resolveLifecycleContract(
        mockRunner,
        { contract_version: 'v3', contract_address: V3_ANVIL_ADDR, chain_id: CHAIN_ID_ANVIL },
        { envOverride: CONFIGURED_ENV }
      );
      assert.equal(resolvedAnvil.version, 'v3');
      assert.equal(resolvedAnvil.chainId, CHAIN_ID_ANVIL);
      assert.equal(resolvedAnvil.address.toLowerCase(), V3_ANVIL_ADDR.toLowerCase());
      assert.ok(resolvedAnvil.contract.interface.hasFunction('fundDealWithConsent'));
      assert.ok(resolvedAnvil.contract.interface.hasFunction('fundRegisteredDeal'));
      assert.ok(resolvedAnvil.contract.interface.hasFunction('registerAgreementAmendment'));
      assert.ok(resolvedAnvil.contract.interface.hasFunction('extendDeliveryDeadline'));

      const resolvedSepolia = resolveLifecycleContract(
        mockRunner,
        { contract_version: 'v3', contract_address: V3_SEPOLIA_ADDR, chain_id: CHAIN_ID_SEPOLIA },
        { envOverride: CONFIGURED_ENV }
      );
      assert.equal(resolvedSepolia.version, 'v3');
      assert.equal(resolvedSepolia.chainId, CHAIN_ID_SEPOLIA);
      assert.equal(resolvedSepolia.address.toLowerCase(), V3_SEPOLIA_ADDR.toLowerCase());
    });
  });

  describe('3. Lifecycle Operations Routing & Execution Across V1/V2/V3', () => {
    it('routes confirmDelivery, withdrawPayment, refundBuyer, cancelExpired, raiseDispute, resolveDispute to V1, V2, and V3', async () => {
      let calledAddress = '';
      const anvilSigner = createMockSigner(31337n, (addr) => {
        calledAddress = addr;
      });
      const sepoliaSigner = createMockSigner(11155111n, (addr) => {
        calledAddress = addr;
      });
      const opts = { envOverride: CONFIGURED_ENV };

      await confirmDeliveryOnChain(1, anvilSigner, { contract_version: 'v1', contract_address: V1_ADDR }, opts);
      assert.equal(calledAddress.toLowerCase(), V1_ADDR.toLowerCase());

      await withdrawPaymentOnChain(2, anvilSigner, { contract_version: 'v2', contract_address: V2_ADDR }, opts);
      assert.equal(calledAddress.toLowerCase(), V2_ADDR.toLowerCase());

      await refundBuyerOnChain(
        3,
        anvilSigner,
        { contract_version: 'v3', contract_address: V3_ANVIL_ADDR, chain_id: CHAIN_ID_ANVIL },
        opts
      );
      assert.equal(calledAddress.toLowerCase(), V3_ANVIL_ADDR.toLowerCase());

      await cancelExpiredOnChain(
        4,
        sepoliaSigner,
        { contract_version: 'v3', contract_address: V3_SEPOLIA_ADDR, chain_id: CHAIN_ID_SEPOLIA },
        opts
      );
      assert.equal(calledAddress.toLowerCase(), V3_SEPOLIA_ADDR.toLowerCase());

      await raiseDisputeOnChain(
        5,
        anvilSigner,
        { contract_version: 'v3', contract_address: V3_ANVIL_ADDR, chain_id: CHAIN_ID_ANVIL },
        opts
      );
      assert.equal(calledAddress.toLowerCase(), V3_ANVIL_ADDR.toLowerCase());

      await resolveDisputeOnChain(
        6,
        true,
        sepoliaSigner,
        { contract_version: 'v3', contract_address: V3_SEPOLIA_ADDR, chain_id: CHAIN_ID_SEPOLIA },
        opts
      );
      assert.equal(calledAddress.toLowerCase(), V3_SEPOLIA_ADDR.toLowerCase());
    });
  });
});
