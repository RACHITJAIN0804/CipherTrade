// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test, stdError} from "forge-std/Test.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {MockUSDT} from "../src/mocks/MockUSDT.sol";

contract SafeERC20Caller {
    using SafeERC20 for IERC20;

    function pull(address token, address from, address to, uint256 amount) external {
        IERC20(token).safeTransferFrom(from, to, amount);
    }

    function push(address token, address to, uint256 amount) external {
        IERC20(token).safeTransfer(to, amount);
    }

    function setAllowance(address token, address spender, uint256 amount) external {
        IERC20(token).forceApprove(spender, amount);
    }
}

contract MockUSDTTest is Test {
    MockUSDT internal usdt;
    SafeERC20Caller internal safeCaller;

    address internal owner = address(this);
    address internal alice = makeAddr("alice");
    address internal bob = makeAddr("bob");

    function setUp() public {
        usdt = new MockUSDT();
        safeCaller = new SafeERC20Caller();
    }

    function test_metadata_and_initial_supply() public view {
        assertEq(usdt.name(), "Tether USD");
        assertEq(usdt.symbol(), "USDT");
        assertEq(usdt.decimals(), 6);
        assertEq(usdt.totalSupply(), 1_000_000 * 1e6);
        assertEq(usdt.balanceOf(owner), 1_000_000 * 1e6);
        assertEq(usdt.owner(), owner);
    }

    function test_owner_only_mint_succeeds() public {
        uint256 amount = 5_000 * 1e6;
        usdt.mint(alice, amount);
        assertEq(usdt.balanceOf(alice), amount);
        assertEq(usdt.totalSupply(), 1_000_000 * 1e6 + amount);
    }

    function test_unauthorized_mint_reverts() public {
        vm.prank(alice);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, alice));
        usdt.mint(alice, 100 * 1e6);
    }

    function test_zero_address_guards() public {
        vm.expectRevert("Mint to zero address");
        usdt.mint(address(0), 100 * 1e6);

        vm.expectRevert("Transfer to zero address");
        usdt.transfer(address(0), 100 * 1e6);

        vm.expectRevert("Approve to zero address");
        usdt.approve(address(0), 100 * 1e6);

        usdt.approve(bob, 100 * 1e6);
        vm.prank(bob);
        vm.expectRevert("Transfer to zero address");
        usdt.transferFrom(owner, address(0), 50 * 1e6);
    }

    function test_transfer_and_transfer_from_void_return_accounting() public {
        usdt.mint(alice, 1_000 * 1e6);

        vm.prank(alice);
        usdt.transfer(bob, 250 * 1e6);
        assertEq(usdt.balanceOf(alice), 750 * 1e6);
        assertEq(usdt.balanceOf(bob), 250 * 1e6);

        vm.prank(alice);
        usdt.approve(bob, 300 * 1e6);

        vm.prank(bob);
        usdt.transferFrom(alice, bob, 200 * 1e6);
        assertEq(usdt.balanceOf(alice), 550 * 1e6);
        assertEq(usdt.balanceOf(bob), 450 * 1e6);
        assertEq(usdt.allowance(alice, bob), 100 * 1e6);
    }

    function test_zero_reset_allowance_enforcement() public {
        vm.startPrank(alice);
        usdt.approve(bob, 500 * 1e6);
        assertEq(usdt.allowance(alice, bob), 500 * 1e6);

        // Re-approving a non-zero value without resetting to 0 reverts
        vm.expectRevert("Reset allowance to 0 first");
        usdt.approve(bob, 600 * 1e6);

        // Reset to 0, then set new allowance
        usdt.approve(bob, 0);
        assertEq(usdt.allowance(alice, bob), 0);
        usdt.approve(bob, 600 * 1e6);
        assertEq(usdt.allowance(alice, bob), 600 * 1e6);
        vm.stopPrank();
    }

    function test_safe_erc20_compatibility() public {
        usdt.mint(alice, 2_000 * 1e6);

        vm.prank(alice);
        usdt.approve(address(safeCaller), 1_000 * 1e6);

        // SafeERC20 handles void-return transferFrom
        safeCaller.pull(address(usdt), alice, address(safeCaller), 750 * 1e6);
        assertEq(usdt.balanceOf(alice), 1_250 * 1e6);
        assertEq(usdt.balanceOf(address(safeCaller)), 750 * 1e6);

        // SafeERC20 handles void-return transfer
        safeCaller.push(address(usdt), bob, 300 * 1e6);
        assertEq(usdt.balanceOf(bob), 300 * 1e6);
        assertEq(usdt.balanceOf(address(safeCaller)), 450 * 1e6);

        // SafeERC20 forceApprove handles zero-reset requirement cleanly
        safeCaller.setAllowance(address(usdt), bob, 100 * 1e6);
        assertEq(usdt.allowance(address(safeCaller), bob), 100 * 1e6);
        safeCaller.setAllowance(address(usdt), bob, 200 * 1e6);
        assertEq(usdt.allowance(address(safeCaller), bob), 200 * 1e6);
    }

    function test_zero_value_self_and_full_balance_transfers() public {
        uint256 initialAlice = 400 * 1e6;
        usdt.mint(alice, initialAlice);

        // Zero transfer preserves balances
        vm.prank(alice);
        usdt.transfer(bob, 0);
        assertEq(usdt.balanceOf(alice), initialAlice);
        assertEq(usdt.balanceOf(bob), 0);

        // Self-transfer preserves balance
        vm.prank(alice);
        usdt.transfer(alice, 150 * 1e6);
        assertEq(usdt.balanceOf(alice), initialAlice);

        // Zero transferFrom preserves balance and allowance
        vm.prank(alice);
        usdt.approve(bob, 100 * 1e6);
        vm.prank(bob);
        usdt.transferFrom(alice, bob, 0);
        assertEq(usdt.balanceOf(alice), initialAlice);
        assertEq(usdt.allowance(alice, bob), 100 * 1e6);

        // Full-balance transfer leaves sender at 0
        vm.prank(alice);
        usdt.transfer(bob, initialAlice);
        assertEq(usdt.balanceOf(alice), 0);
        assertEq(usdt.balanceOf(bob), initialAlice);
    }

    function test_insufficient_balance_allowance_and_zero_from_revert() public {
        usdt.mint(alice, 100 * 1e6);

        // Insufficient balance in transfer
        vm.prank(alice);
        vm.expectRevert("Insufficient balance");
        usdt.transfer(bob, 101 * 1e6);
        assertEq(usdt.balanceOf(alice), 100 * 1e6);

        // Insufficient balance in transferFrom
        vm.prank(alice);
        usdt.approve(bob, 500 * 1e6);
        vm.prank(bob);
        vm.expectRevert("Insufficient balance");
        usdt.transferFrom(alice, bob, 101 * 1e6);
        assertEq(usdt.balanceOf(alice), 100 * 1e6);
        assertEq(usdt.allowance(alice, bob), 500 * 1e6);

        // Insufficient allowance in transferFrom
        vm.prank(alice);
        usdt.approve(bob, 0);
        vm.prank(alice);
        usdt.approve(bob, 25 * 1e6);
        vm.prank(bob);
        vm.expectRevert("Insufficient allowance");
        usdt.transferFrom(alice, bob, 26 * 1e6);
        assertEq(usdt.balanceOf(alice), 100 * 1e6);
        assertEq(usdt.allowance(alice, bob), 25 * 1e6);

        // Zero `from` address in transferFrom reverts
        vm.prank(bob);
        vm.expectRevert("Transfer from zero address");
        usdt.transferFrom(address(0), bob, 1);
    }

    function test_checked_arithmetic_overflow_reverts() public {
        // Mint up to type(uint256).max, then confirm Solidity 0.8.24 checked arithmetic panics on +1
        usdt.mint(alice, type(uint256).max - usdt.totalSupply());
        vm.expectRevert(stdError.arithmeticError);
        usdt.mint(bob, 1);
    }

    function test_ownable2step_pending_owner_and_mint_handoff() public {
        // Transfer initiates 2-step handoff; owner stays unchanged until accepted
        usdt.transferOwnership(alice);
        assertEq(usdt.owner(), owner);
        assertEq(usdt.pendingOwner(), alice);

        // Unauthorized account cannot accept pending ownership
        vm.prank(bob);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, bob));
        usdt.acceptOwnership();

        // Original owner retains minting until acceptance, then loses minting upon acceptance
        usdt.mint(bob, 10 * 1e6);
        assertEq(usdt.balanceOf(bob), 10 * 1e6);

        vm.prank(alice);
        usdt.acceptOwnership();
        assertEq(usdt.owner(), alice);
        assertEq(usdt.pendingOwner(), address(0));

        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, owner));
        usdt.mint(bob, 10 * 1e6);

        vm.prank(alice);
        usdt.mint(bob, 25 * 1e6);
        assertEq(usdt.balanceOf(bob), 35 * 1e6);
    }
}
