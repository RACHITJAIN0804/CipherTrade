// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {DeployV3Script} from "../script/DeployV3.s.sol";
import {CipherTradeEscrowV3} from "../src/CipherTradeEscrowV3.sol";

contract DeployTestUSDC is ERC20 {
    constructor() ERC20("USD Coin", "USDC") {}

    function decimals() public pure override returns (uint8) {
        return 6;
    }
}

contract DeployTestUSDC18 is ERC20 {
    constructor() ERC20("USD Coin 18", "USDC") {}
}

contract RevertingDecimalsToken {
    function decimals() external pure returns (uint8) {
        revert("decimals reverted");
    }
}

contract DeployV3Test is Test {
    // Anvil #0 key/address (used strictly for local Foundry simulation tests)
    uint256 internal constant DEPLOYER_PK = 0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80;
    address internal constant DEPLOYER = 0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266;
    address internal constant ARBITRATOR = 0x70997970C51812dc3A010C7d01b50e0d17dc79C8;
    address internal constant TREASURY = 0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65;
    address internal constant COLD_OWNER = 0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC;
    address internal constant CIRCLE_SEPOLIA_USDC = 0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238;

    DeployV3Script internal script;
    DeployTestUSDC internal localUsdc;

    function setUp() public {
        script = new DeployV3Script();
        localUsdc = new DeployTestUSDC();
    }

    function _setValidBaseEnv(address usdcAddr) internal {
        vm.setEnv("INITIAL_OWNER", vm.toString(DEPLOYER));
        vm.setEnv("ARBITRATOR", vm.toString(ARBITRATOR));
        vm.setEnv("TREASURY", vm.toString(TREASURY));
        vm.setEnv("PLATFORM_FEE_BPS", "250");
        vm.setEnv("USDC_TOKEN", vm.toString(usdcAddr));
        vm.setEnv("PRIVATE_KEY", vm.toString(DEPLOYER_PK));
        vm.setEnv("DEPLOY_MOCK_USDT", "false");
        vm.setEnv("USDT_TOKEN", "");
        vm.setEnv("NEW_OWNER", "");
    }

    /// @dev Runs DeployV3Script end-to-end validation sequentially in one test to avoid
    ///      process-wide vm.setEnv contention across Foundry's parallel test workers.
    function test_deploy_v3_script_scenarios_and_fail_closed_guards() public {
        // 1. Anvil deployment with MockUSDT + Ownable2Step pending owner handoff
        vm.chainId(31337);
        _setValidBaseEnv(address(localUsdc));
        vm.setEnv("DEPLOY_MOCK_USDT", "true");
        vm.setEnv("NEW_OWNER", vm.toString(COLD_OWNER));

        DeployV3Script.DeployResult memory anvilRes = script.run();
        assertTrue(address(anvilRes.escrow) != address(0));
        assertTrue(address(anvilRes.mockUsdt) != address(0));
        assertEq(anvilRes.usdtToken, address(anvilRes.mockUsdt));
        assertEq(anvilRes.escrow.arbitrator(), ARBITRATOR);
        assertEq(anvilRes.escrow.treasury(), TREASURY);
        assertEq(anvilRes.escrow.feeBps(), 250);
        assertTrue(anvilRes.escrow.isTokenAllowed(address(0)));
        assertTrue(anvilRes.escrow.isTokenAllowed(address(localUsdc)));
        assertTrue(anvilRes.escrow.isTokenAllowed(address(anvilRes.mockUsdt)));
        assertEq(anvilRes.mockUsdt.owner(), DEPLOYER);
        assertEq(anvilRes.mockUsdt.decimals(), 6);
        assertEq(anvilRes.mockUsdt.symbol(), "USDT");
        assertEq(anvilRes.escrow.owner(), DEPLOYER);
        assertEq(anvilRes.escrow.pendingOwner(), COLD_OWNER);
        assertEq(anvilRes.mockUsdtPendingOwner, COLD_OWNER);
        assertEq(anvilRes.mockUsdt.pendingOwner(), COLD_OWNER);

        vm.prank(COLD_OWNER);
        anvilRes.escrow.acceptOwnership();
        assertEq(anvilRes.escrow.owner(), COLD_OWNER);

        vm.prank(COLD_OWNER);
        anvilRes.mockUsdt.acceptOwnership();
        assertEq(anvilRes.mockUsdt.owner(), COLD_OWNER);
        assertEq(anvilRes.mockUsdt.pendingOwner(), address(0));

        // 2. Sepolia dry-run simulation with Circle USDC and MockUSDT
        vm.chainId(11155111);
        vm.etch(CIRCLE_SEPOLIA_USDC, address(localUsdc).code);
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("DEPLOY_MOCK_USDT", "true");

        DeployV3Script.DeployResult memory sepoliaRes = script.run();
        assertEq(sepoliaRes.usdcToken, CIRCLE_SEPOLIA_USDC);
        assertTrue(sepoliaRes.escrow.isTokenAllowed(address(0)));
        assertTrue(sepoliaRes.escrow.isTokenAllowed(CIRCLE_SEPOLIA_USDC));
        assertTrue(sepoliaRes.escrow.isTokenAllowed(address(sepoliaRes.mockUsdt)));
        assertEq(sepoliaRes.pendingOwner, address(0));
        assertEq(sepoliaRes.escrow.owner(), DEPLOYER);

        // 3. Sepolia missing/empty required env var fails closed
        _setValidBaseEnv(address(localUsdc));
        vm.setEnv("USDC_TOKEN", "");
        vm.expectRevert();
        script.run();

        // 4. Zero addresses revert
        _setValidBaseEnv(address(localUsdc));
        vm.setEnv("ARBITRATOR", vm.toString(address(0)));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.ZeroAddress.selector, "ARBITRATOR"));
        script.run();

        _setValidBaseEnv(address(localUsdc));
        vm.setEnv("TREASURY", vm.toString(address(0)));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.ZeroAddress.selector, "TREASURY"));
        script.run();

        _setValidBaseEnv(address(0));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.ZeroAddress.selector, "USDC_TOKEN"));
        script.run();

        // 5. Excessive PLATFORM_FEE_BPS reverts
        _setValidBaseEnv(address(localUsdc));
        vm.setEnv("PLATFORM_FEE_BPS", "501");
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.InvalidFeeBps.selector, 501, 500));
        script.run();

        // 6. Mismatched deployer != INITIAL_OWNER reverts
        _setValidBaseEnv(address(localUsdc));
        vm.setEnv("INITIAL_OWNER", vm.toString(COLD_OWNER));
        vm.expectRevert(
            abi.encodeWithSelector(DeployV3Script.DeployerMustEqualInitialOwner.selector, DEPLOYER, COLD_OWNER)
        );
        script.run();

        // 7. USDC without deployed bytecode reverts
        address eoa = makeAddr("notAContract");
        _setValidBaseEnv(eoa);
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.NoCodeAtAddress.selector, "USDC_TOKEN", eoa));
        script.run();

        // 8. Existing USDT_TOKEN when DEPLOY_MOCK_USDT=false
        vm.chainId(11155111);
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("USDT_TOKEN", vm.toString(address(anvilRes.mockUsdt)));
        DeployV3Script.DeployResult memory existingUsdtRes = script.run();
        assertEq(address(existingUsdtRes.mockUsdt), address(0));
        assertEq(existingUsdtRes.usdtToken, address(anvilRes.mockUsdt));
        assertTrue(existingUsdtRes.escrow.isTokenAllowed(address(anvilRes.mockUsdt)));

        // 9. Conflicting DEPLOY_MOCK_USDT=true and USDT_TOKEN reverts
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("DEPLOY_MOCK_USDT", "true");
        vm.setEnv("USDT_TOKEN", vm.toString(address(anvilRes.mockUsdt)));
        vm.expectRevert(DeployV3Script.ConflictingUsdtConfiguration.selector);
        script.run();

        // 10. Unsupported chain reverts
        vm.chainId(1);
        _setValidBaseEnv(address(localUsdc));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.UnsupportedChain.selector, 1));
        script.run();

        // 11. INITIAL_OWNER == address(0) reverts
        vm.chainId(11155111);
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("INITIAL_OWNER", vm.toString(address(0)));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.ZeroAddress.selector, "INITIAL_OWNER"));
        script.run();

        // 12. NEW_OWNER == address(0) reverts
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("NEW_OWNER", vm.toString(address(0)));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.ZeroAddress.selector, "NEW_OWNER"));
        script.run();

        // 13. NEW_OWNER == INITIAL_OWNER reverts
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("NEW_OWNER", vm.toString(DEPLOYER));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.InvalidNewOwner.selector, DEPLOYER));
        script.run();

        // 14. Zero PRIVATE_KEY reverts
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("PRIVATE_KEY", "0");
        vm.expectRevert(DeployV3Script.ZeroPrivateKey.selector);
        script.run();

        // 15. USDT_TOKEN zero address and EOA without bytecode revert
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("USDT_TOKEN", vm.toString(address(0)));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.ZeroAddress.selector, "USDT_TOKEN"));
        script.run();

        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("USDT_TOKEN", vm.toString(eoa));
        vm.expectRevert(abi.encodeWithSelector(DeployV3Script.NoCodeAtAddress.selector, "USDT_TOKEN", eoa));
        script.run();

        // 16. DefaultSenderNotAllowed on Sepolia when PRIVATE_KEY is unset and sender is Foundry default sender
        address defaultSender = 0x1804c8AB1F12E6bbf3894d4083f33e07309d1f38;
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("PRIVATE_KEY", "");
        vm.setEnv("INITIAL_OWNER", vm.toString(defaultSender));
        vm.prank(defaultSender);
        vm.expectRevert(DeployV3Script.DefaultSenderNotAllowed.selector);
        script.run();

        // 17. Wrong USDC decimals (18 != 6) and reverting decimals() revert cleanly
        DeployTestUSDC18 usdc18 = new DeployTestUSDC18();
        _setValidBaseEnv(address(usdc18));
        vm.expectRevert(
            abi.encodeWithSelector(DeployV3Script.InvalidTokenDecimals.selector, "USDC_TOKEN", address(usdc18), 18, 6)
        );
        script.run();

        RevertingDecimalsToken revertingToken = new RevertingDecimalsToken();
        _setValidBaseEnv(address(revertingToken));
        vm.expectRevert(
            abi.encodeWithSelector(
                DeployV3Script.TokenDecimalsReadFailed.selector, "USDC_TOKEN", address(revertingToken)
            )
        );
        script.run();

        // 18. Duplicate privileged roles revert to enforce separation of duties
        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("TREASURY", vm.toString(DEPLOYER));
        vm.expectRevert(
            abi.encodeWithSelector(
                DeployV3Script.DuplicatePrivilegedRole.selector, "INITIAL_OWNER", "TREASURY", DEPLOYER
            )
        );
        script.run();

        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("ARBITRATOR", vm.toString(DEPLOYER));
        vm.expectRevert(
            abi.encodeWithSelector(
                DeployV3Script.DuplicatePrivilegedRole.selector, "INITIAL_OWNER", "ARBITRATOR", DEPLOYER
            )
        );
        script.run();

        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("ARBITRATOR", vm.toString(TREASURY));
        vm.expectRevert(
            abi.encodeWithSelector(DeployV3Script.DuplicatePrivilegedRole.selector, "ARBITRATOR", "TREASURY", TREASURY)
        );
        script.run();

        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("NEW_OWNER", vm.toString(TREASURY));
        vm.expectRevert(
            abi.encodeWithSelector(DeployV3Script.DuplicatePrivilegedRole.selector, "NEW_OWNER", "TREASURY", TREASURY)
        );
        script.run();

        _setValidBaseEnv(CIRCLE_SEPOLIA_USDC);
        vm.setEnv("NEW_OWNER", vm.toString(ARBITRATOR));
        vm.expectRevert(
            abi.encodeWithSelector(
                DeployV3Script.DuplicatePrivilegedRole.selector, "NEW_OWNER", "ARBITRATOR", ARBITRATOR
            )
        );
        script.run();
    }
}
