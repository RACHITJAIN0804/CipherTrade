// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {CipherTradeEscrowV3} from "../src/CipherTradeEscrowV3.sol";
import {MockUSDT} from "../src/mocks/MockUSDT.sol";

/**
 * @title DeployV3Script
 * @notice Production-safe Foundry deployment and initial configuration script for CipherTradeEscrowV3.
 *
 * Supported networks:
 *   - Local Anvil: chainId == 31337
 *   - Sepolia Testnet: chainId == 11155111
 *
 * Required environment variables (fail-closed — no unsafe defaults):
 *   - INITIAL_OWNER       : Address set as V3 initialOwner (must equal broadcasting deployer)
 *   - ARBITRATOR          : Immutable arbitrator address
 *   - TREASURY            : Default protocol treasury address
 *   - PLATFORM_FEE_BPS    : Default protocol fee in basis points (0..500)
 *   - USDC_TOKEN          : Deployed ERC-20 USDC address (Sepolia Circle USDC: 0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238)
 *
 * Signer configuration:
 *   - Either `PRIVATE_KEY` env var OR Foundry CLI keystore / hardware signer (`--account`, `--private-key`).
 *   - Secrets are NEVER logged.
 *
 * Optional environment variables:
 *   - DEPLOY_MOCK_USDT    : "true" to deploy project-controlled MockUSDT and allowlist it
 *   - USDT_TOKEN          : Existing ERC-20 USDT address to allowlist (valid only when DEPLOY_MOCK_USDT is false)
 *   - NEW_OWNER           : Proposed owner for post-configuration Ownable2Step handoff (requires acceptOwnership())
 */
contract DeployV3Script is Script {
    uint256 public constant ANVIL_CHAIN_ID = 31337;
    uint256 public constant SEPOLIA_CHAIN_ID = 11155111;
    uint256 public constant MAX_FEE_BPS = 500;
    address internal constant FOUNDRY_DEFAULT_SENDER = 0x1804c8AB1F12E6bbf3894d4083f33e07309d1f38;

    error UnsupportedChain(uint256 chainId);
    error ZeroAddress(string label);
    error InvalidFeeBps(uint256 provided, uint256 maxAllowed);
    error NoCodeAtAddress(string label, address target);
    error DeployerMustEqualInitialOwner(address deployer, address initialOwner);
    error DefaultSenderNotAllowed();
    error ConflictingUsdtConfiguration();
    error InvalidNewOwner(address newOwner);
    error ZeroPrivateKey();
    error PostDeployInvariantFailed(string reason);

    struct DeployConfig {
        address initialOwner;
        address arbitrator;
        address treasury;
        uint256 feeBps;
        address usdcToken;
        bool deployMockUsdt;
        address configuredUsdtToken;
        address newOwner;
        bool hasPrivateKey;
        uint256 deployerPrivateKey;
    }

    struct DeployResult {
        CipherTradeEscrowV3 escrow;
        MockUSDT mockUsdt;
        address usdcToken;
        address usdtToken;
        address pendingOwner;
    }

    function run() external returns (DeployResult memory result) {
        DeployConfig memory cfg = _loadAndValidateConfig();
        result = _executeDeployment(cfg);
        _verifyPostDeployState(cfg, result);
        _logDeploymentSummary(result);
    }

    function _loadAndValidateConfig() internal view returns (DeployConfig memory cfg) {
        if (block.chainid != ANVIL_CHAIN_ID && block.chainid != SEPOLIA_CHAIN_ID) {
            revert UnsupportedChain(block.chainid);
        }

        cfg.initialOwner = vm.envAddress("INITIAL_OWNER");
        if (cfg.initialOwner == address(0)) revert ZeroAddress("INITIAL_OWNER");

        cfg.arbitrator = vm.envAddress("ARBITRATOR");
        if (cfg.arbitrator == address(0)) revert ZeroAddress("ARBITRATOR");

        cfg.treasury = vm.envAddress("TREASURY");
        if (cfg.treasury == address(0)) revert ZeroAddress("TREASURY");

        cfg.feeBps = vm.envUint("PLATFORM_FEE_BPS");
        if (cfg.feeBps > MAX_FEE_BPS) revert InvalidFeeBps(cfg.feeBps, MAX_FEE_BPS);

        cfg.usdcToken = vm.envAddress("USDC_TOKEN");
        if (cfg.usdcToken == address(0)) revert ZeroAddress("USDC_TOKEN");
        if (cfg.usdcToken.code.length == 0) revert NoCodeAtAddress("USDC_TOKEN", cfg.usdcToken);

        cfg.deployMockUsdt = vm.envOr("DEPLOY_MOCK_USDT", false);
        bool hasUsdtTokenEnv = bytes(vm.envOr("USDT_TOKEN", string(""))).length > 0;
        if (cfg.deployMockUsdt && hasUsdtTokenEnv) {
            revert ConflictingUsdtConfiguration();
        }
        if (!cfg.deployMockUsdt && hasUsdtTokenEnv) {
            cfg.configuredUsdtToken = vm.envAddress("USDT_TOKEN");
            if (cfg.configuredUsdtToken == address(0)) revert ZeroAddress("USDT_TOKEN");
            if (cfg.configuredUsdtToken.code.length == 0) {
                revert NoCodeAtAddress("USDT_TOKEN", cfg.configuredUsdtToken);
            }
        }

        if (bytes(vm.envOr("NEW_OWNER", string(""))).length > 0) {
            cfg.newOwner = vm.envAddress("NEW_OWNER");
            if (cfg.newOwner == address(0)) revert ZeroAddress("NEW_OWNER");
            if (cfg.newOwner == cfg.initialOwner) revert InvalidNewOwner(cfg.newOwner);
        }

        cfg.hasPrivateKey = bytes(vm.envOr("PRIVATE_KEY", string(""))).length > 0;
        address deployer;
        if (cfg.hasPrivateKey) {
            cfg.deployerPrivateKey = vm.envUint("PRIVATE_KEY");
            if (cfg.deployerPrivateKey == 0) revert ZeroPrivateKey();
            deployer = vm.addr(cfg.deployerPrivateKey);
        } else {
            deployer = msg.sender;
            if (block.chainid != ANVIL_CHAIN_ID && deployer == FOUNDRY_DEFAULT_SENDER) {
                revert DefaultSenderNotAllowed();
            }
        }

        if (deployer != cfg.initialOwner) {
            revert DeployerMustEqualInitialOwner(deployer, cfg.initialOwner);
        }
    }

    function _executeDeployment(DeployConfig memory cfg) internal returns (DeployResult memory result) {
        if (cfg.hasPrivateKey) {
            vm.startBroadcast(cfg.deployerPrivateKey);
        } else {
            vm.startBroadcast();
        }

        CipherTradeEscrowV3 escrow = new CipherTradeEscrowV3(cfg.initialOwner, cfg.arbitrator, cfg.treasury, cfg.feeBps);
        escrow.setTokenAllowed(cfg.usdcToken, true);

        MockUSDT mockUsdt = MockUSDT(address(0));
        address usdtToken = cfg.configuredUsdtToken;
        if (cfg.deployMockUsdt) {
            mockUsdt = new MockUSDT();
            usdtToken = address(mockUsdt);
            escrow.setTokenAllowed(usdtToken, true);
        } else if (usdtToken != address(0)) {
            escrow.setTokenAllowed(usdtToken, true);
        }

        if (cfg.newOwner != address(0)) {
            escrow.transferOwnership(cfg.newOwner);
        }

        vm.stopBroadcast();

        result = DeployResult({
            escrow: escrow,
            mockUsdt: mockUsdt,
            usdcToken: cfg.usdcToken,
            usdtToken: usdtToken,
            pendingOwner: escrow.pendingOwner()
        });
    }

    function _verifyPostDeployState(DeployConfig memory cfg, DeployResult memory result) internal view {
        CipherTradeEscrowV3 escrow = result.escrow;
        if (escrow.owner() != cfg.initialOwner) revert PostDeployInvariantFailed("owner mismatch");
        if (escrow.feeBps() > escrow.MAX_FEE_BPS()) revert PostDeployInvariantFailed("feeBps exceeds MAX_FEE_BPS");
        if (!escrow.isTokenAllowed(address(0))) revert PostDeployInvariantFailed("native ETH not allowlisted");
        if (!escrow.isTokenAllowed(result.usdcToken)) revert PostDeployInvariantFailed("USDC allowlist check failed");

        if (cfg.deployMockUsdt) {
            MockUSDT mockUsdt = result.mockUsdt;
            if (address(mockUsdt).code.length == 0) revert PostDeployInvariantFailed("MockUSDT has no bytecode");
            if (mockUsdt.owner() != cfg.initialOwner) revert PostDeployInvariantFailed("MockUSDT owner mismatch");
            if (mockUsdt.decimals() != 6) revert PostDeployInvariantFailed("MockUSDT decimals must be 6");
            if (keccak256(bytes(mockUsdt.symbol())) != keccak256(bytes("USDT"))) {
                revert PostDeployInvariantFailed("MockUSDT symbol must be USDT");
            }
        }

        if (result.usdtToken != address(0) && !escrow.isTokenAllowed(result.usdtToken)) {
            revert PostDeployInvariantFailed("USDT allowlist check failed");
        }
    }

    function _logDeploymentSummary(DeployResult memory result) internal view {
        CipherTradeEscrowV3 escrow = result.escrow;
        console2.log("=== CipherTradeEscrowV3 Deployment Summary ===");
        console2.log("  chainId                   :", block.chainid);
        console2.log("  v3Contract                :", address(escrow));
        console2.log("  mockUsdtContract          :", address(result.mockUsdt));
        console2.log("  owner                     :", escrow.owner());
        console2.log("  pendingOwner              :", result.pendingOwner);
        console2.log("  arbitrator                :", escrow.arbitrator());
        console2.log("  treasury                  :", escrow.treasury());
        console2.log("  feeBps                    :", escrow.feeBps());
        console2.log("  usdcToken                 :", result.usdcToken);
        console2.log("  usdtToken                 :", result.usdtToken);
        console2.log("  ethAllowed                :", escrow.isTokenAllowed(address(0)));
        console2.log("  usdcAllowed               :", escrow.isTokenAllowed(result.usdcToken));
        console2.log(
            "  usdtAllowed               :",
            result.usdtToken != address(0) ? escrow.isTokenAllowed(result.usdtToken) : false
        );
        console2.log("  domainSeparator           :", vm.toString(escrow.domainSeparator()));
        console2.log("  AGREEMENT_TERMS_TYPEHASH  :", vm.toString(escrow.AGREEMENT_TERMS_TYPEHASH()));
        if (result.pendingOwner != address(0)) {
            console2.log("  NOTICE: Ownership handoff is PENDING until pendingOwner calls acceptOwnership().");
        }
    }
}
