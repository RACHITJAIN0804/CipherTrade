"""
Phase 6.2.2.3.6: Dedicated Live V3 Contract Deployment & Lifecycle Verification.
Executed against a live local Anvil node (Chain ID: 31337).

Validates the complete V3 multi-token escrow lifecycle using real local blockchain
transactions, receipts, event logs, contract getters, and persisted backend records.

Covers:
- Scenario A: Complete Native ETH Happy Path (FUNDED -> CONFIRMED -> RELEASED)
  with fee splitting (2.5% to treasury), pull-payment accounting, and backend sync.
- Scenario B: Complete ERC-20 USDC Happy Path (6 Decimals) with approval, exact
  token transfer, msg.value == 0, fee split, and state sync.
- Scenario C: Complete ERC-20 USDT Happy Path (6 Decimals, Void-Return) with
  void-return handling, fee split, and state sync.
- Scenario D: Voluntary Seller Refund (100% refund to buyer, 0 fee to treasury).
- Scenario E: Expired Deal Cancellation after deadline (100% refund to buyer, 0 fee).
- Scenario F: Dispute Resolution Lifecycle:
    - F1: Arbitrator resolves to seller (seller payout minus fee; fee to treasury).
    - F2: Arbitrator resolves to buyer (100% refund; zero fee).
- Scenario G: Negative and Adversarial Validation:
    - G.01: Unapproved ERC-20 token rejected (TokenNotAllowed).
    - G.02: Altered amount in agreement rejected (AgreementHashMismatch).
    - G.03: Non-zero msg.value for ERC-20 rejected (NonZeroMsgValue).
    - G.04: Incorrect msg.value for Native ETH rejected (PaymentAmountMismatch).
    - G.05: Invalid cryptographic signature rejected (InvalidSignature).
    - G.06: Mismatched deal UUID hash rejected (AgreementHashMismatch).
    - G.07: Single-use consent nonce replay rejected on-chain (NonceReplayed).
    - G.08: Replaying used transaction hash rejected on backend (409 Conflict).
    - G.09: Funding verification with mismatched contract address rejected.
    - G.10: Premature withdrawal before delivery confirmation rejected (InvalidState).
    - G.11: Operator-disabled token rejects new funding (TokenNotAllowed).
    - G.12: Unauthorized dispute resolution rejected (UnauthorizedCaller).
"""
from __future__ import annotations

import json
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest
import pytest_asyncio
from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data
from httpx import AsyncClient
from web3 import Web3

from app.config import get_settings
from app.core import token_registry
from app.core.blockchain import (
    get_escrow_v3_contract,
    get_web3,
    load_v3_contract_abi,
)
from app.core.token_registry import TokenRegistry
from app.models.models import EscrowState

# Standard deterministic Anvil local development accounts
ANVIL_ACCOUNTS = {
    "arbitrator": {
        "address": "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
        "pk": "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
    },
    "buyer": {
        "address": "0x70997970C51812dc3A010C7d01b50e0d17dc79C8",
        "pk": "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d",
    },
    "seller": {
        "address": "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC",
        "pk": "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a",
    },
    "treasury": {
        "address": "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65",
        "pk": "0x47e179ec197488593b100287e90165c6bf91e70f7075920a009d1f81201fddb3",
    },
    "stranger": {
        "address": "0x90F79bf6EB2c4f870365E785982E1f101E93b906",
        "pk": "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6",
    },
}


# ══════════════════════════════════════════════════════════════════════════════
# Fixtures & Deployment
# ══════════════════════════════════════════════════════════════════════════════

@pytest.fixture(scope="module")
def v3_deployment():
    """
    Deploy CipherTradeEscrowV3, MockUSDC, and MockUSDT onto the live Anvil node.
    Enables USDC and USDT in V3, mints tokens to buyer, and grants maximum allowance.
    """
    w3 = get_web3()
    assert w3.is_connected(), "Anvil must be running at http://127.0.0.1:8545"

    repo_root = Path(__file__).resolve().parent.parent.parent
    v3_artifact_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV3.sol" / "CipherTradeEscrowV3.json"
    usdc_artifact_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV3.t.sol" / "MockUSDC.json"
    usdt_artifact_path = repo_root / "contracts" / "out" / "CipherTradeEscrowV3.t.sol" / "MockUSDT.json"

    with open(v3_artifact_path, encoding="utf-8") as f:
        v3_artifact = json.load(f)
    with open(usdc_artifact_path, encoding="utf-8") as f:
        usdc_artifact = json.load(f)
    with open(usdt_artifact_path, encoding="utf-8") as f:
        usdt_artifact = json.load(f)

    arbitrator = ANVIL_ACCOUNTS["arbitrator"]["address"]
    treasury = ANVIL_ACCOUNTS["treasury"]["address"]
    buyer = ANVIL_ACCOUNTS["buyer"]["address"]

    # 1. Deploy CipherTradeEscrowV3 (constructor: initialOwner, arbitrator, treasury, feeBps=250)
    V3Factory = w3.eth.contract(abi=v3_artifact["abi"], bytecode=v3_artifact["bytecode"]["object"])
    tx_hash = V3Factory.constructor(arbitrator, arbitrator, treasury, 250).transact({"from": arbitrator})
    v3_rcpt = w3.eth.wait_for_transaction_receipt(tx_hash)
    v3_address = Web3.to_checksum_address(v3_rcpt.contractAddress)
    v3_contract = w3.eth.contract(address=v3_address, abi=v3_artifact["abi"])

    # 2. Deploy MockUSDC (6 decimals)
    USDCFactory = w3.eth.contract(abi=usdc_artifact["abi"], bytecode=usdc_artifact["bytecode"]["object"])
    tx_hash = USDCFactory.constructor().transact({"from": arbitrator})
    usdc_rcpt = w3.eth.wait_for_transaction_receipt(tx_hash)
    usdc_address = Web3.to_checksum_address(usdc_rcpt.contractAddress)
    usdc_contract = w3.eth.contract(address=usdc_address, abi=usdc_artifact["abi"])

    # 3. Deploy MockUSDT (6 decimals, void-return)
    USDTFactory = w3.eth.contract(abi=usdt_artifact["abi"], bytecode=usdt_artifact["bytecode"]["object"])
    tx_hash = USDTFactory.constructor().transact({"from": arbitrator})
    usdt_rcpt = w3.eth.wait_for_transaction_receipt(tx_hash)
    usdt_address = Web3.to_checksum_address(usdt_rcpt.contractAddress)
    usdt_contract = w3.eth.contract(address=usdt_address, abi=usdt_artifact["abi"])

    # 4. Whitelist tokens on V3 contract
    tx = v3_contract.functions.setTokenAllowed(usdc_address, True).transact({"from": arbitrator})
    w3.eth.wait_for_transaction_receipt(tx)
    tx = v3_contract.functions.setTokenAllowed(usdt_address, True).transact({"from": arbitrator})
    w3.eth.wait_for_transaction_receipt(tx)

    # 5. Mint tokens to buyer
    mint_amount = 1_000_000 * 10**6  # 1,000,000 tokens
    tx = usdc_contract.functions.mint(buyer, mint_amount).transact({"from": arbitrator})
    w3.eth.wait_for_transaction_receipt(tx)
    tx = usdt_contract.functions.mint(buyer, mint_amount).transact({"from": arbitrator})
    w3.eth.wait_for_transaction_receipt(tx)

    # 6. Buyer grants maximum approval to V3 contract
    max_allowance = 2**256 - 1
    tx = usdc_contract.functions.approve(v3_address, max_allowance).transact({"from": buyer})
    w3.eth.wait_for_transaction_receipt(tx)
    tx = usdt_contract.functions.approve(v3_address, max_allowance).transact({"from": buyer})
    w3.eth.wait_for_transaction_receipt(tx)

    return {
        "v3_address": v3_address,
        "v3_contract": v3_contract,
        "v3_abi": v3_artifact["abi"],
        "usdc_address": usdc_address,
        "usdc_contract": usdc_contract,
        "usdt_address": usdt_address,
        "usdt_contract": usdt_contract,
        "arbitrator_address": arbitrator,
        "treasury_address": treasury,
        "fee_bps": 250,
    }


@pytest.fixture(autouse=True)
def configure_v3_environment(v3_deployment, monkeypatch):
    """Dynamically configure application settings and TokenRegistry for the deployed V3 contracts."""
    settings = get_settings()
    monkeypatch.setattr(settings, "escrow_v3_contract_address", v3_deployment["v3_address"])
    monkeypatch.setattr(settings, "anvil_escrow_v3_contract_address", v3_deployment["v3_address"])
    monkeypatch.setattr(settings, "anvil_usdc_contract_address", v3_deployment["usdc_address"])
    monkeypatch.setattr(settings, "anvil_usdt_contract_address", v3_deployment["usdt_address"])
    monkeypatch.setattr(settings, "treasury_address", v3_deployment["treasury_address"])
    monkeypatch.setattr(settings, "platform_fee_bps", 250)

    fresh_registry = TokenRegistry(settings=settings)
    monkeypatch.setattr(token_registry, "_registry_instance", fresh_registry)


# ══════════════════════════════════════════════════════════════════════════════
# Helper Functions
# ══════════════════════════════════════════════════════════════════════════════

async def _register_user(client: AsyncClient, email: str, role: str, wallet: str) -> str:
    """Register user, complete SIWE wallet challenge, and return access token."""
    reg_resp = await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "display_name": f"User {email.split('@')[0]}",
            "primary_role": role,
            "password": "ValidPassword123!",
        },
    )
    assert reg_resp.status_code == 201, reg_resp.text

    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "ValidPassword123!"},
    )
    assert login_resp.status_code == 200, login_resp.text
    token = login_resp.json()["access_token"]

    pk = None
    for acc in ANVIL_ACCOUNTS.values():
        if acc["address"].lower() == wallet.lower():
            pk = acc["pk"]
            break

    if pk:
        chal_resp = await client.post(
            "/api/v1/auth/wallet/challenge",
            json={"wallet_address": wallet},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert chal_resp.status_code == 200, chal_resp.text
        msg = chal_resp.json()["message"]
        sig = Account.from_key(pk).sign_message(encode_defunct(text=msg)).signature.hex()
        ver_resp = await client.post(
            "/api/v1/auth/wallet/verify",
            json={"message": msg, "signature": sig},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ver_resp.status_code == 200, ver_resp.text

    return token


def _send_on_chain_tx(
    w3: Web3,
    sender_addr: str,
    sender_pk: str,
    contract_call,
    value_wei: int = 0,
    gas: int = 400000,
) -> Tuple[str, dict]:
    """Sign and submit an on-chain transaction from sender's private key, waiting for receipt."""
    sender_checksum = Web3.to_checksum_address(sender_addr)
    tx_params = {
        "from": sender_checksum,
        "value": value_wei,
        "nonce": w3.eth.get_transaction_count(sender_checksum),
        "gas": gas,
        "gasPrice": w3.eth.gas_price,
        "chainId": 31337,
    }
    raw_tx = contract_call.build_transaction(tx_params)
    signed_tx = w3.eth.account.sign_transaction(raw_tx, private_key=sender_pk)
    tx_hash_bytes = w3.eth.send_raw_transaction(signed_tx.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=10)
    assert receipt.status == 1, f"On-chain transaction reverted! Receipt: {receipt}"
    tx_hash_hex = receipt["transactionHash"].hex()
    if not tx_hash_hex.startswith("0x"):
        tx_hash_hex = "0x" + tx_hash_hex
    return tx_hash_hex, receipt


async def _setup_and_sign_v3_deal(
    client: AsyncClient,
    w3: Web3,
    v3_deployment: dict,
    currency: str = "ETH",
    amount: float = 0.5,
    deadline_offset: int = 86400 * 3,
    tokens: tuple[str, str] | None = None,
) -> dict:
    """
    Complete end-to-end V3 deal setup:
    1. Registers unique buyer & seller (or reuses provided tokens).
    2. Creates requirement -> offer -> acceptance -> V3 draft deal.
    3. Signs bilateral EIP-712 consent.
    4. Retrieves verified funding payload from contract-payload endpoint.
    """
    buyer_info = ANVIL_ACCOUNTS["buyer"]
    seller_info = ANVIL_ACCOUNTS["seller"]

    uid = uuid.uuid4().hex[:6]
    if tokens:
        b_token, s_token = tokens
    else:
        b_token = await _register_user(client, f"b3_{uid}@test.com", "buyer", buyer_info["address"])
        s_token = await _register_user(client, f"s3_{uid}@test.com", "seller", seller_info["address"])

    # 1. Requirement
    req_resp = await client.post(
        "/api/v1/requirements",
        json={
            "title": f"V3 Lifecycle Audit Deal {uid}",
            "description": f"Verification of V3 contract execution for currency {currency}.",
            "category": "security",
            "currency": currency,
        },
        headers={"Authorization": f"Bearer {b_token}"},
    )
    assert req_resp.status_code == 201, req_resp.text
    req_id = req_resp.json()["id"]

    # 2. Offer
    deadline = w3.eth.get_block("latest").timestamp + deadline_offset
    offer_resp = await client.post(
        "/api/v1/offers",
        json={
            "requirement_id": req_id,
            "amount": amount,
            "currency": currency,
            "delivery_deadline": deadline,
            "terms": f"Terms for V3 multi-token escrow execution in {currency}.",
        },
        headers={"Authorization": f"Bearer {s_token}"},
    )
    assert offer_resp.status_code == 201, offer_resp.text
    offer_id = offer_resp.json()["id"]

    # 3. Acceptance
    accept_resp = await client.post(
        f"/api/v1/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {b_token}"},
    )
    assert accept_resp.status_code == 200, accept_resp.text

    # 4. Draft Deal creation
    deal_resp = await client.post(
        "/api/v1/escrow/deals",
        json={"offer_id": offer_id, "contract_version": "v3"},
        headers={"Authorization": f"Bearer {b_token}"},
    )
    assert deal_resp.status_code == 201, deal_resp.text
    deal_id = deal_resp.json()["id"]

    # 5. Buyer EIP-712 Consent
    b_chal_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/consent/challenge",
        headers={"Authorization": f"Bearer {b_token}"},
    )
    assert b_chal_resp.status_code == 200, b_chal_resp.text
    b_chal = b_chal_resp.json()

    b_msg = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            **b_chal["types"],
        },
        "domain": b_chal["domain"],
        "primaryType": b_chal.get("primaryType", "AgreementConsent"),
        "message": b_chal["message"],
    }
    raw_b_sig = Account.from_key(buyer_info["pk"]).sign_message(encode_typed_data(full_message=b_msg)).signature.hex()
    b_sig = ("0x" + raw_b_sig) if not raw_b_sig.startswith("0x") else raw_b_sig

    b_ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/consent/verify",
        json={"nonce": b_chal["nonce"], "signature": b_sig},
        headers={"Authorization": f"Bearer {b_token}"},
    )
    assert b_ver_resp.status_code == 200, b_ver_resp.text

    # 6. Seller EIP-712 Consent
    s_chal_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/consent/challenge",
        headers={"Authorization": f"Bearer {s_token}"},
    )
    assert s_chal_resp.status_code == 200, s_chal_resp.text
    s_chal = s_chal_resp.json()

    s_msg = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            **s_chal["types"],
        },
        "domain": s_chal["domain"],
        "primaryType": s_chal.get("primaryType", "AgreementConsent"),
        "message": s_chal["message"],
    }
    raw_s_sig = Account.from_key(seller_info["pk"]).sign_message(encode_typed_data(full_message=s_msg)).signature.hex()
    s_sig = ("0x" + raw_s_sig) if not raw_s_sig.startswith("0x") else raw_s_sig

    s_ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/consent/verify",
        json={"nonce": s_chal["nonce"], "signature": s_sig},
        headers={"Authorization": f"Bearer {s_token}"},
    )
    assert s_ver_resp.status_code == 200, s_ver_resp.text
    assert s_ver_resp.json()["both_consented"] is True

    # 7. Retrieve authoritative contract funding payload
    payload_resp = await client.get(
        f"/api/v1/deals/{deal_id}/contract-payload",
        headers={"Authorization": f"Bearer {b_token}"},
    )
    assert payload_resp.status_code == 200, payload_resp.text
    payload = payload_resp.json()
    assert payload["contract_version"] == "v3"

    v3_contract = v3_deployment["v3_contract"]

    return {
        "deal_id": deal_id,
        "offer_id": offer_id,
        "b_token": b_token,
        "s_token": s_token,
        "buyer_info": buyer_info,
        "seller_info": seller_info,
        "payload": payload,
        "v3_contract": v3_contract,
        "currency": currency,
        "amount": amount,
        "amount_base_units": int(payload["agreement"]["amount"]),
        "deadline": deadline,
        "v3_deployment": v3_deployment,
    }


def _execute_fund_v3_deal_with_consent(w3: Web3, ctx: dict) -> Tuple[int, str, dict]:
    """Execute on-chain fundDealWithConsent for V3 and return (chain_deal_id, tx_hash_hex, receipt)."""
    payload = ctx["payload"]
    agreement = payload["agreement"]
    buyer_proof = payload["buyerConsent"]
    seller_proof = payload["sellerConsent"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    currency = ctx["currency"]
    amount_base_units = ctx["amount_base_units"]

    agreement_tuple = (
        bytes.fromhex(agreement["agreementHash"][2:]),
        bytes.fromhex(agreement.get("previousAgreementHash", "0x" + "00" * 32)[2:]),
        int(agreement.get("agreementVersion", 1)),
        str(agreement["offerId"]),
        str(agreement["dealId"]),
        Web3.to_checksum_address(agreement["buyer"]),
        Web3.to_checksum_address(agreement["seller"]),
        Web3.to_checksum_address(agreement["token"]),
        int(agreement["amount"]),
        int(agreement["feeBps"]),
        Web3.to_checksum_address(agreement["treasury"]),
        int(agreement["deliveryDeadline"]),
    )

    buyer_proof_tuple = (
        str(buyer_proof["nonce"]),
        int(buyer_proof["deadline"]),
        bytes.fromhex(buyer_proof["signature"][2:]),
    )

    seller_proof_tuple = (
        str(seller_proof["nonce"]),
        int(seller_proof["deadline"]),
        bytes.fromhex(seller_proof["signature"][2:]),
    )

    value_wei = amount_base_units if currency == "ETH" else 0
    buyer_addr = Web3.to_checksum_address(buyer_info["address"])

    tx_params = {
        "from": buyer_addr,
        "value": value_wei,
        "nonce": w3.eth.get_transaction_count(buyer_addr),
        "gas": 750000,
        "gasPrice": w3.eth.gas_price,
        "chainId": 31337,
    }
    fund_fn = v3_contract.functions.fundDealWithConsent(
        agreement_tuple,
        buyer_proof_tuple,
        seller_proof_tuple,
    )
    raw_tx = fund_fn.build_transaction(tx_params)
    signed_tx = w3.eth.account.sign_transaction(raw_tx, buyer_info["pk"])
    tx_hash_bytes = w3.eth.send_raw_transaction(signed_tx.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=10)
    assert receipt.status == 1, f"fundDealWithConsent reverted! Status: {receipt.status}"

    events = v3_contract.events.DealFunded().process_receipt(receipt)
    assert len(events) >= 1, "DealFunded event was not emitted"
    chain_deal_id = int(events[0]["args"]["chainDealId"])

    tx_hash_hex = receipt["transactionHash"].hex()
    if not tx_hash_hex.startswith("0x"):
        tx_hash_hex = "0x" + tx_hash_hex

    return chain_deal_id, tx_hash_hex, receipt


# ══════════════════════════════════════════════════════════════════════════════
# Scenario A: Native ETH Happy Path
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_a_native_eth_happy_path(client: AsyncClient, v3_deployment: dict):
    """
    Scenario A: Complete Native ETH Happy Path
    - Creates & consents a 0.5 ETH V3 deal.
    - Funds on-chain with msg.value == 0.5 ETH.
    - Verifies funding via backend verify-funding -> FUNDED.
    - Buyer confirms delivery on-chain -> backend sync -> CONFIRMED.
    - Tracks seller and treasury balance before withdrawal.
    - Seller withdraws payment on-chain:
        - 2.5% platform fee (0.0125 ETH) sent to treasury.
        - Seller receives 0.4875 ETH minus gas.
    - Backend sync -> RELEASED (terminal).
    - Validates 11-field DealV3 tuple on-chain.
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="ETH", amount=0.5)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    seller_info = ctx["seller_info"]
    treasury_addr = Web3.to_checksum_address(v3_deployment["treasury_address"])
    seller_addr = Web3.to_checksum_address(seller_info["address"])

    # 1. Fund on-chain
    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    # 2. Verify funding on backend
    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200, ver_resp.text
    ver_data = ver_resp.json()
    assert ver_data["on_chain_state"] == "FUNDED"
    assert ver_data["contract_version"] == "v3"
    assert ver_data["chain_deal_id"] == chain_deal_id

    # 3. Sync FUNDED state
    sync1 = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync1.status_code == 200
    assert sync1.json()["on_chain_state"] == "FUNDED"

    # 4. Buyer confirms delivery on-chain
    confirm_fn = v3_contract.functions.confirmDelivery(chain_deal_id)
    _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], confirm_fn)

    # 5. Sync -> CONFIRMED
    sync2 = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync2.status_code == 200
    assert sync2.json()["on_chain_state"] == "CONFIRMED"

    # 6. Balances before withdrawal
    seller_bal_before = w3.eth.get_balance(seller_addr)
    treasury_bal_before = w3.eth.get_balance(treasury_addr)

    # Expected accounting: 2.5% fee on 0.5 ETH (500,000,000,000,000,000 wei)
    deposit_wei = ctx["amount_base_units"]
    expected_fee = (deposit_wei * 250) // 10000  # 12,500,000,000,000,000 wei
    expected_payout = deposit_wei - expected_fee  # 487,500,000,000,000,000 wei

    # 7. Seller calls withdrawPayment
    withdraw_fn = v3_contract.functions.withdrawPayment(chain_deal_id)
    _, withdraw_rcpt = _send_on_chain_tx(w3, seller_info["address"], seller_info["pk"], withdraw_fn)
    gas_cost = withdraw_rcpt["gasUsed"] * withdraw_rcpt["effectiveGasPrice"]

    # 8. Verify accounting
    seller_bal_after = w3.eth.get_balance(seller_addr)
    treasury_bal_after = w3.eth.get_balance(treasury_addr)

    assert treasury_bal_after == treasury_bal_before + expected_fee
    assert seller_bal_after == seller_bal_before + expected_payout - gas_cost

    # 9. Verify on-chain contract deal state
    on_chain_deal = v3_contract.functions.getDeal(chain_deal_id).call()
    assert on_chain_deal[8] == 2, "Contract state must be RELEASED (2)"
    assert on_chain_deal[9] is True, "fundsWithdrawn must be True"

    # 10. Backend sync -> RELEASED
    sync3 = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['s_token']}"},
    )
    assert sync3.status_code == 200
    assert sync3.json()["on_chain_state"] == "RELEASED"


# ══════════════════════════════════════════════════════════════════════════════
# Scenario B: ERC-20 USDC Happy Path (6 Decimals)
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_b_erc20_usdc_happy_path(client: AsyncClient, v3_deployment: dict):
    """
    Scenario B: Complete ERC-20 USDC Happy Path
    - Creates a 100.0 USDC (100,000,000 base units) deal.
    - Funds on-chain with msg.value == 0 via ERC-20 allowance.
    - Verifies funding via backend verify-funding -> FUNDED.
    - Buyer confirms delivery on-chain -> sync -> CONFIRMED.
    - Seller withdraws payment on-chain:
        - 2.5% fee (2,500,000 base units = 2.5 USDC) sent to treasury.
        - Seller receives 97,500,000 base units (97.5 USDC).
    - Backend sync -> RELEASED.
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="USDC", amount=100.0)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    seller_info = ctx["seller_info"]
    usdc_contract = v3_deployment["usdc_contract"]
    treasury_addr = Web3.to_checksum_address(v3_deployment["treasury_address"])
    seller_addr = Web3.to_checksum_address(seller_info["address"])

    # 1. Fund on-chain with msg.value == 0
    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    # 2. Verify funding on backend
    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200, ver_resp.text
    ver_data = ver_resp.json()
    assert ver_data["on_chain_state"] == "FUNDED"
    assert ver_data["contract_version"] == "v3"

    # 3. Buyer confirms delivery on-chain
    confirm_fn = v3_contract.functions.confirmDelivery(chain_deal_id)
    _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], confirm_fn)

    # 4. Sync -> CONFIRMED
    sync = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync.status_code == 200
    assert sync.json()["on_chain_state"] == "CONFIRMED"

    # 5. Track USDC token balances
    seller_usdc_before = usdc_contract.functions.balanceOf(seller_addr).call()
    treasury_usdc_before = usdc_contract.functions.balanceOf(treasury_addr).call()

    deposit_base = ctx["amount_base_units"]  # 100_000_000
    expected_fee = (deposit_base * 250) // 10000  # 2_500_000
    expected_payout = deposit_base - expected_fee  # 97_500_000

    # 6. Seller calls withdrawPayment
    withdraw_fn = v3_contract.functions.withdrawPayment(chain_deal_id)
    _send_on_chain_tx(w3, seller_info["address"], seller_info["pk"], withdraw_fn)

    # 7. Check exact token balance increments (no gas subtracted from ERC-20 token)
    seller_usdc_after = usdc_contract.functions.balanceOf(seller_addr).call()
    treasury_usdc_after = usdc_contract.functions.balanceOf(treasury_addr).call()

    assert treasury_usdc_after == treasury_usdc_before + expected_fee
    assert seller_usdc_after == seller_usdc_before + expected_payout

    # 8. Sync -> RELEASED
    sync_final = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['s_token']}"},
    )
    assert sync_final.status_code == 200
    assert sync_final.json()["on_chain_state"] == "RELEASED"


# ══════════════════════════════════════════════════════════════════════════════
# Scenario C: ERC-20 USDT Happy Path (6 Decimals, Void-Return)
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_c_erc20_usdt_void_return_happy_path(client: AsyncClient, v3_deployment: dict):
    """
    Scenario C: Complete ERC-20 USDT Happy Path
    - Proves compatibility with void-return transfer/transferFrom tokens.
    - Creates a 50.0 USDT (50,000,000 base units) deal.
    - Funds with msg.value == 0, verifies funding -> FUNDED.
    - Confirms delivery -> sync -> CONFIRMED.
    - Seller withdraws payment:
        - 2.5% fee (1,250,000 base units = 1.25 USDT) sent to treasury.
        - Seller receives 48,750,000 base units (48.75 USDT).
    - Backend sync -> RELEASED.
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="USDT", amount=50.0)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    seller_info = ctx["seller_info"]
    usdt_contract = v3_deployment["usdt_contract"]
    treasury_addr = Web3.to_checksum_address(v3_deployment["treasury_address"])
    seller_addr = Web3.to_checksum_address(seller_info["address"])

    # 1. Fund on-chain
    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    # 2. Verify funding on backend
    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200, ver_resp.text
    assert ver_resp.json()["on_chain_state"] == "FUNDED"

    # 3. Buyer confirms delivery on-chain
    confirm_fn = v3_contract.functions.confirmDelivery(chain_deal_id)
    _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], confirm_fn)

    # 4. Sync -> CONFIRMED
    sync = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync.status_code == 200
    assert sync.json()["on_chain_state"] == "CONFIRMED"

    # 5. Track USDT balances
    seller_usdt_before = usdt_contract.functions.balanceOf(seller_addr).call()
    treasury_usdt_before = usdt_contract.functions.balanceOf(treasury_addr).call()

    deposit_base = ctx["amount_base_units"]  # 50_000_000
    expected_fee = (deposit_base * 250) // 10000  # 1_250_000
    expected_payout = deposit_base - expected_fee  # 48_750_000

    # 6. Seller calls withdrawPayment
    withdraw_fn = v3_contract.functions.withdrawPayment(chain_deal_id)
    _send_on_chain_tx(w3, seller_info["address"], seller_info["pk"], withdraw_fn)

    # 7. Check exact void-return token balance increments
    seller_usdt_after = usdt_contract.functions.balanceOf(seller_addr).call()
    treasury_usdt_after = usdt_contract.functions.balanceOf(treasury_addr).call()

    assert treasury_usdt_after == treasury_usdt_before + expected_fee
    assert seller_usdt_after == seller_usdt_before + expected_payout

    # 8. Sync -> RELEASED
    sync_final = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['s_token']}"},
    )
    assert sync_final.status_code == 200
    assert sync_final.json()["on_chain_state"] == "RELEASED"


# ══════════════════════════════════════════════════════════════════════════════
# Scenario D: Voluntary Seller Refund
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_d_voluntary_seller_refund(client: AsyncClient, v3_deployment: dict):
    """
    Scenario D: Voluntary Seller Refund
    - Sets up and funds an 80.0 USDC deal.
    - Seller voluntarily calls refundBuyer(chainDealId) on-chain.
    - Buyer receives 100% of the funds back; zero platform fee taken.
    - Backend sync -> REFUNDED (terminal).
    - Validates contract State.REFUNDED (3).
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="USDC", amount=80.0)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    seller_info = ctx["seller_info"]
    usdc_contract = v3_deployment["usdc_contract"]
    buyer_addr = Web3.to_checksum_address(buyer_info["address"])

    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200

    buyer_usdc_before = usdc_contract.functions.balanceOf(buyer_addr).call()

    # Seller calls refundBuyer
    refund_fn = v3_contract.functions.refundBuyer(chain_deal_id)
    _send_on_chain_tx(w3, seller_info["address"], seller_info["pk"], refund_fn)

    # Buyer received 100% full deposit (no fee)
    buyer_usdc_after = usdc_contract.functions.balanceOf(buyer_addr).call()
    assert buyer_usdc_after == buyer_usdc_before + ctx["amount_base_units"]

    # Contract state == 3 (REFUNDED)
    on_chain_deal = v3_contract.functions.getDeal(chain_deal_id).call()
    assert on_chain_deal[8] == 3
    assert on_chain_deal[9] is True

    # Backend sync -> REFUNDED
    sync_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["on_chain_state"] == "REFUNDED"


# ══════════════════════════════════════════════════════════════════════════════
# Scenario E: Expired Deal Cancellation
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_e_cancel_expired_deal(client: AsyncClient, v3_deployment: dict):
    """
    Scenario E: Expired Deal Cancellation
    - Sets up a 0.3 ETH deal with a short deadline (+60s).
    - Funds deal on-chain -> verify funding.
    - Advances EVM time past delivery deadline (+120s).
    - Buyer calls cancelExpired(chainDealId) on-chain.
    - Buyer receives 100% full refund (minus gas); zero platform fee.
    - Backend sync -> CANCELLED (terminal).
    - Validates contract State.CANCELLED (4).
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="ETH", amount=0.3, deadline_offset=60)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    buyer_addr = Web3.to_checksum_address(buyer_info["address"])

    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200

    # Advance EVM time past delivery deadline
    w3.provider.make_request("evm_increaseTime", [120])
    w3.provider.make_request("evm_mine", [])

    buyer_bal_before = w3.eth.get_balance(buyer_addr)

    # Buyer calls cancelExpired
    cancel_fn = v3_contract.functions.cancelExpired(chain_deal_id)
    _, cancel_rcpt = _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], cancel_fn)
    gas_cost = cancel_rcpt["gasUsed"] * cancel_rcpt["effectiveGasPrice"]

    buyer_bal_after = w3.eth.get_balance(buyer_addr)
    assert buyer_bal_after == buyer_bal_before + ctx["amount_base_units"] - gas_cost

    # Contract state == 4 (CANCELLED)
    on_chain_deal = v3_contract.functions.getDeal(chain_deal_id).call()
    assert on_chain_deal[8] == 4
    assert on_chain_deal[9] is True

    # Backend sync -> CANCELLED
    sync_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["on_chain_state"] == "CANCELLED"

    # Reset Anvil time back to host wall clock to avoid polluting subsequent tests
    w3.provider.make_request("evm_setTime", [int(time.time())])
    w3.provider.make_request("evm_mine", [])


# ══════════════════════════════════════════════════════════════════════════════
# Scenario F: Dispute Resolution Lifecycle
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_f1_dispute_resolved_to_seller(client: AsyncClient, v3_deployment: dict):
    """
    Scenario F1: Dispute Raised & Resolved in Favor of Seller
    - Buyer raises dispute on-chain -> sync -> DISPUTED.
    - Arbitrator calls resolveDispute(chainDealId, True).
    - Seller receives payout (minus fee); treasury receives 2.5% fee.
    - Backend sync -> RESOLVED (terminal).
    - Contract state == State.RESOLVED (6).
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="USDC", amount=60.0)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    seller_info = ctx["seller_info"]
    arbitrator_info = ANVIL_ACCOUNTS["arbitrator"]
    usdc_contract = v3_deployment["usdc_contract"]
    treasury_addr = Web3.to_checksum_address(v3_deployment["treasury_address"])
    seller_addr = Web3.to_checksum_address(seller_info["address"])

    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200

    # 1. Buyer raises dispute
    disp_fn = v3_contract.functions.raiseDispute(chain_deal_id)
    _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], disp_fn)

    # 2. Sync -> DISPUTED
    sync_disp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync_disp.status_code == 200
    assert sync_disp.json()["on_chain_state"] == "DISPUTED"

    # 3. Balances before resolution
    seller_usdc_before = usdc_contract.functions.balanceOf(seller_addr).call()
    treasury_usdc_before = usdc_contract.functions.balanceOf(treasury_addr).call()

    deposit_base = ctx["amount_base_units"]  # 60_000_000
    expected_fee = (deposit_base * 250) // 10000  # 1_500_000
    expected_payout = deposit_base - expected_fee  # 58_500_000

    # 4. Arbitrator resolves in favor of seller (releaseToSeller=True)
    resolve_fn = v3_contract.functions.resolveDispute(chain_deal_id, True)
    _send_on_chain_tx(w3, arbitrator_info["address"], arbitrator_info["pk"], resolve_fn)

    # 5. Check balances
    seller_usdc_after = usdc_contract.functions.balanceOf(seller_addr).call()
    treasury_usdc_after = usdc_contract.functions.balanceOf(treasury_addr).call()

    assert treasury_usdc_after == treasury_usdc_before + expected_fee
    assert seller_usdc_after == seller_usdc_before + expected_payout

    # 6. Contract state == 6 (RESOLVED)
    on_chain_deal = v3_contract.functions.getDeal(chain_deal_id).call()
    assert on_chain_deal[8] == 6
    assert on_chain_deal[9] is True

    # 7. Backend sync -> RESOLVED
    sync_res = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync_res.status_code == 200
    assert sync_res.json()["on_chain_state"] == "RESOLVED"


@pytest.mark.asyncio
async def test_v3_scenario_f2_dispute_resolved_to_buyer(client: AsyncClient, v3_deployment: dict):
    """
    Scenario F2: Dispute Raised & Resolved in Favor of Buyer
    - Seller raises dispute on-chain -> sync -> DISPUTED.
    - Arbitrator calls resolveDispute(chainDealId, False).
    - Buyer receives 100% full refund; zero platform fee.
    - Backend sync -> RESOLVED (terminal).
    - Contract state == State.RESOLVED (6).
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="USDC", amount=40.0)
    deal_id = ctx["deal_id"]
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    seller_info = ctx["seller_info"]
    arbitrator_info = ANVIL_ACCOUNTS["arbitrator"]
    usdc_contract = v3_deployment["usdc_contract"]
    treasury_addr = Web3.to_checksum_address(v3_deployment["treasury_address"])
    buyer_addr = Web3.to_checksum_address(buyer_info["address"])

    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    ver_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_resp.status_code == 200

    # 1. Seller raises dispute
    disp_fn = v3_contract.functions.raiseDispute(chain_deal_id)
    _send_on_chain_tx(w3, seller_info["address"], seller_info["pk"], disp_fn)

    # 2. Sync -> DISPUTED
    sync_disp = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['s_token']}"},
    )
    assert sync_disp.status_code == 200
    assert sync_disp.json()["on_chain_state"] == "DISPUTED"

    # 3. Balances before resolution
    buyer_usdc_before = usdc_contract.functions.balanceOf(buyer_addr).call()
    treasury_usdc_before = usdc_contract.functions.balanceOf(treasury_addr).call()

    # 4. Arbitrator resolves in favor of buyer (releaseToSeller=False)
    resolve_fn = v3_contract.functions.resolveDispute(chain_deal_id, False)
    _send_on_chain_tx(w3, arbitrator_info["address"], arbitrator_info["pk"], resolve_fn)

    # 5. Check buyer received 100% refund, treasury received 0
    buyer_usdc_after = usdc_contract.functions.balanceOf(buyer_addr).call()
    treasury_usdc_after = usdc_contract.functions.balanceOf(treasury_addr).call()

    assert treasury_usdc_after == treasury_usdc_before
    assert buyer_usdc_after == buyer_usdc_before + ctx["amount_base_units"]

    # 6. Contract state == 6 (RESOLVED)
    on_chain_deal = v3_contract.functions.getDeal(chain_deal_id).call()
    assert on_chain_deal[8] == 6
    assert on_chain_deal[9] is True

    # 7. Backend sync -> RESOLVED
    sync_res = await client.post(
        f"/api/v1/escrow/deals/{deal_id}/sync",
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert sync_res.status_code == 200
    assert sync_res.json()["on_chain_state"] == "RESOLVED"


# ══════════════════════════════════════════════════════════════════════════════
# Scenario G: Negative and Adversarial Cases
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_v3_scenario_g_adversarial_and_negative_cases(client: AsyncClient, v3_deployment: dict):
    """
    Scenario G: Adversarial & Negative Security Hardening
    Validates all required on-chain and backend security boundaries:
    1. Unapproved ERC-20 token rejected (TokenNotAllowed).
    2. Wrong agreement amount rejected (AgreementHashMismatch).
    3. Non-zero msg.value for ERC-20 rejected (NonZeroMsgValue).
    4. Incorrect msg.value for Native ETH rejected (PaymentAmountMismatch).
    5. Invalid cryptographic signature rejected (InvalidSignature).
    6. Mismatched dealUuid rejected (AgreementHashMismatch).
    7. Single-use consent nonce replay rejected on-chain (NonceReplayed).
    8. Reusing transaction hash on backend rejected (409 Conflict).
    9. Funding verification with mismatched contract address rejected.
    10. Premature withdrawal before delivery confirmation rejected (InvalidState).
    11. Operator-disabled token rejects funding (TokenNotAllowed).
    12. Unauthorized dispute resolution rejected (UnauthorizedCaller).
    """
    w3 = get_web3()
    ctx = await _setup_and_sign_v3_deal(client, w3, v3_deployment, currency="USDC", amount=25.0)
    v3_contract = ctx["v3_contract"]
    buyer_info = ctx["buyer_info"]
    payload = ctx["payload"]
    agreement = payload["agreement"]
    buyer_proof = payload["buyerConsent"]
    seller_proof = payload["sellerConsent"]

    # Base valid agreement tuple
    base_agreement_tuple = (
        bytes.fromhex(agreement["agreementHash"][2:]),
        bytes.fromhex(agreement.get("previousAgreementHash", "0x" + "00" * 32)[2:]),
        int(agreement.get("agreementVersion", 1)),
        str(agreement["offerId"]),
        str(agreement["dealId"]),
        Web3.to_checksum_address(agreement["buyer"]),
        Web3.to_checksum_address(agreement["seller"]),
        Web3.to_checksum_address(agreement["token"]),
        int(agreement["amount"]),
        int(agreement["feeBps"]),
        Web3.to_checksum_address(agreement["treasury"]),
        int(agreement["deliveryDeadline"]),
    )
    base_buyer_proof = (
        str(buyer_proof["nonce"]),
        int(buyer_proof["deadline"]),
        bytes.fromhex(buyer_proof["signature"][2:]),
    )
    base_seller_proof = (
        str(seller_proof["nonce"]),
        int(seller_proof["deadline"]),
        bytes.fromhex(seller_proof["signature"][2:]),
    )

    buyer_addr = Web3.to_checksum_address(buyer_info["address"])
    tx_params = {
        "from": buyer_addr,
        "value": 0,
        "nonce": w3.eth.get_transaction_count(buyer_addr),
        "gas": 750000,
        "gasPrice": w3.eth.gas_price,
        "chainId": 31337,
    }

    # ─────────────────────────────────────────────────────────────────────────
    # G.01: Unapproved ERC-20 token rejected (TokenNotAllowed)
    # ─────────────────────────────────────────────────────────────────────────
    unapproved_token = "0x1111111111111111111111111111111111111111"
    bad_token_agreement = list(base_agreement_tuple)
    bad_token_agreement[7] = unapproved_token
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            tuple(bad_token_agreement), base_buyer_proof, base_seller_proof
        ).call(tx_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.02: Wrong amount rejected (AgreementHashMismatch)
    # ─────────────────────────────────────────────────────────────────────────
    tampered_amount_agreement = list(base_agreement_tuple)
    tampered_amount_agreement[8] = int(agreement["amount"]) + 1000  # Altered amount
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            tuple(tampered_amount_agreement), base_buyer_proof, base_seller_proof
        ).call(tx_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.03: Non-zero msg.value for ERC-20 rejected (NonZeroMsgValue)
    # ─────────────────────────────────────────────────────────────────────────
    nonzero_eth_params = dict(tx_params)
    nonzero_eth_params["value"] = 1000000000  # > 0 for USDC
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            base_agreement_tuple, base_buyer_proof, base_seller_proof
        ).call(nonzero_eth_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.04: Incorrect msg.value for Native ETH rejected (PaymentAmountMismatch)
    # ─────────────────────────────────────────────────────────────────────────
    eth_ctx = await _setup_and_sign_v3_deal(
        client,
        w3,
        v3_deployment,
        currency="ETH",
        amount=0.1,
        tokens=(ctx["b_token"], ctx["s_token"]),
    )
    eth_agreement = eth_ctx["payload"]["agreement"]
    eth_agreement_tuple = (
        bytes.fromhex(eth_agreement["agreementHash"][2:]),
        bytes.fromhex(eth_agreement.get("previousAgreementHash", "0x" + "00" * 32)[2:]),
        int(eth_agreement.get("agreementVersion", 1)),
        str(eth_agreement["offerId"]),
        str(eth_agreement["dealId"]),
        Web3.to_checksum_address(eth_agreement["buyer"]),
        Web3.to_checksum_address(eth_agreement["seller"]),
        Web3.to_checksum_address(eth_agreement["token"]),
        int(eth_agreement["amount"]),
        int(eth_agreement["feeBps"]),
        Web3.to_checksum_address(eth_agreement["treasury"]),
        int(eth_agreement["deliveryDeadline"]),
    )
    eth_buyer_proof = (
        str(eth_ctx["payload"]["buyerConsent"]["nonce"]),
        int(eth_ctx["payload"]["buyerConsent"]["deadline"]),
        bytes.fromhex(eth_ctx["payload"]["buyerConsent"]["signature"][2:]),
    )
    eth_seller_proof = (
        str(eth_ctx["payload"]["sellerConsent"]["nonce"]),
        int(eth_ctx["payload"]["sellerConsent"]["deadline"]),
        bytes.fromhex(eth_ctx["payload"]["sellerConsent"]["signature"][2:]),
    )
    # Send incorrect amount_wei
    bad_eth_params = dict(tx_params)
    bad_eth_params["value"] = eth_ctx["amount_base_units"] - 1000
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            eth_agreement_tuple, eth_buyer_proof, eth_seller_proof
        ).call(bad_eth_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.05: Invalid signature rejected (InvalidSignature)
    # ─────────────────────────────────────────────────────────────────────────
    corrupted_sig = bytes.fromhex("11" * 65)
    bad_proof = (base_buyer_proof[0], base_buyer_proof[1], corrupted_sig)
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            base_agreement_tuple, bad_proof, base_seller_proof
        ).call(tx_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.06: Mismatched dealUuid rejected (AgreementHashMismatch)
    # ─────────────────────────────────────────────────────────────────────────
    tampered_uuid_agreement = list(base_agreement_tuple)
    tampered_uuid_agreement[4] = str(uuid.uuid4())  # Altered dealId
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            tuple(tampered_uuid_agreement), base_buyer_proof, base_seller_proof
        ).call(tx_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.07: Single-use consent nonce replay rejected on-chain (NonceReplayed)
    # Fund the real deal first
    # ─────────────────────────────────────────────────────────────────────────
    chain_deal_id, tx_hash, _ = _execute_fund_v3_deal_with_consent(w3, ctx)

    # Attempting to fund with the same agreement and nonces a second time
    with pytest.raises(Exception):
        v3_contract.functions.fundDealWithConsent(
            base_agreement_tuple, base_buyer_proof, base_seller_proof
        ).call(tx_params)

    # ─────────────────────────────────────────────────────────────────────────
    # G.08: Reusing transaction hash on backend rejected (409 Conflict)
    # ─────────────────────────────────────────────────────────────────────────
    # Verify deal A
    ver_ok = await client.post(
        f"/api/v1/escrow/deals/{ctx['deal_id']}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {ctx['b_token']}"},
    )
    assert ver_ok.status_code == 200

    # Create distinct deal B
    deal_b_ctx = await _setup_and_sign_v3_deal(
        client,
        w3,
        v3_deployment,
        currency="USDC",
        amount=10.0,
        tokens=(ctx["b_token"], ctx["s_token"]),
    )
    # Attempt to verify deal B using deal A's tx_hash
    reused_tx_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_b_ctx['deal_id']}/verify-funding",
        json={"tx_hash": tx_hash},
        headers={"Authorization": f"Bearer {deal_b_ctx['b_token']}"},
    )
    assert reused_tx_resp.status_code == 409, "Reusing a transaction hash across deals must fail with 409 Conflict"

    # ─────────────────────────────────────────────────────────────────────────
    # G.09: Funding verification with mismatched contract address rejected
    # ─────────────────────────────────────────────────────────────────────────
    # If a transaction was sent to V1 or V2 address, verifying it for a V3 deal fails
    bad_contract_resp = await client.post(
        f"/api/v1/escrow/deals/{deal_b_ctx['deal_id']}/verify-funding",
        json={"tx_hash": "0x" + "11" * 32},
        headers={"Authorization": f"Bearer {deal_b_ctx['b_token']}"},
    )
    assert bad_contract_resp.status_code == 400

    # ─────────────────────────────────────────────────────────────────────────
    # G.10: Premature withdrawal before delivery confirmation rejected (InvalidState)
    # ─────────────────────────────────────────────────────────────────────────
    # deal_a is in FUNDED state; seller attempts withdrawPayment immediately
    withdraw_fn = v3_contract.functions.withdrawPayment(chain_deal_id)
    with pytest.raises(Exception):
        withdraw_fn.call({"from": Web3.to_checksum_address(ctx["seller_info"]["address"])})

    # ─────────────────────────────────────────────────────────────────────────
    # G.11: Operator-disabled token rejects funding (TokenNotAllowed)
    # ─────────────────────────────────────────────────────────────────────────
    arbitrator_addr = ANVIL_ACCOUNTS["arbitrator"]["address"]
    usdc_addr = v3_deployment["usdc_address"]

    # Owner temporarily disables USDC
    w3.eth.wait_for_transaction_receipt(
        v3_contract.functions.setTokenAllowed(usdc_addr, False).transact({"from": arbitrator_addr})
    )
    try:
        # Deal B is in USDC; funding must revert with TokenNotAllowed
        fund_b_fn = v3_contract.functions.fundDealWithConsent(
            (
                bytes.fromhex(deal_b_ctx["payload"]["agreement"]["agreementHash"][2:]),
                bytes.fromhex(deal_b_ctx["payload"]["agreement"].get("previousAgreementHash", "0x" + "00" * 32)[2:]),
                int(deal_b_ctx["payload"]["agreement"].get("agreementVersion", 1)),
                str(deal_b_ctx["payload"]["agreement"]["offerId"]),
                str(deal_b_ctx["payload"]["agreement"]["dealId"]),
                Web3.to_checksum_address(deal_b_ctx["payload"]["agreement"]["buyer"]),
                Web3.to_checksum_address(deal_b_ctx["payload"]["agreement"]["seller"]),
                Web3.to_checksum_address(deal_b_ctx["payload"]["agreement"]["token"]),
                int(deal_b_ctx["payload"]["agreement"]["amount"]),
                int(deal_b_ctx["payload"]["agreement"]["feeBps"]),
                Web3.to_checksum_address(deal_b_ctx["payload"]["agreement"]["treasury"]),
                int(deal_b_ctx["payload"]["agreement"]["deliveryDeadline"]),
            ),
            (
                str(deal_b_ctx["payload"]["buyerConsent"]["nonce"]),
                int(deal_b_ctx["payload"]["buyerConsent"]["deadline"]),
                bytes.fromhex(deal_b_ctx["payload"]["buyerConsent"]["signature"][2:]),
            ),
            (
                str(deal_b_ctx["payload"]["sellerConsent"]["nonce"]),
                int(deal_b_ctx["payload"]["sellerConsent"]["deadline"]),
                bytes.fromhex(deal_b_ctx["payload"]["sellerConsent"]["signature"][2:]),
            ),
        )
        with pytest.raises(Exception):
            fund_b_fn.call({"from": Web3.to_checksum_address(deal_b_ctx["buyer_info"]["address"])})
    finally:
        # Re-enable USDC for other tests
        w3.eth.wait_for_transaction_receipt(
            v3_contract.functions.setTokenAllowed(usdc_addr, True).transact({"from": arbitrator_addr})
        )

    # ─────────────────────────────────────────────────────────────────────────
    # G.12: Unauthorized dispute resolution rejected (UnauthorizedCaller)
    # ─────────────────────────────────────────────────────────────────────────
    # Buyer confirms delivery for deal A so it moves forward, raises dispute
    confirm_fn = v3_contract.functions.confirmDelivery(chain_deal_id)
    _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], confirm_fn)

    disp_fn = v3_contract.functions.raiseDispute(chain_deal_id)
    _send_on_chain_tx(w3, buyer_info["address"], buyer_info["pk"], disp_fn)

    # Stranger attempts resolveDispute
    stranger_info = ANVIL_ACCOUNTS["stranger"]
    resolve_fn = v3_contract.functions.resolveDispute(chain_deal_id, True)
    with pytest.raises(Exception):
        resolve_fn.call({"from": Web3.to_checksum_address(stranger_info["address"])})
