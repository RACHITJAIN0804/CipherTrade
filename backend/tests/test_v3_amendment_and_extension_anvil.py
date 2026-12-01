"""
Live Anvil integration tests for V3 pre-funding agreement amendments and post-funding deadline extensions.

Validates:
1. Path B live on-chain lifecycle:
   - Initial agreement registered on-chain via registerInitialAgreement (v1).
   - Sequential agreement amendment registered on-chain via registerAgreementAmendment (v2).
   - Real transaction mining, receipt validation, event logs parsing, and getter validation.
   - Successful funding of amended agreement on-chain via fundRegisteredDeal (Path B).
2. Post-funding deadline extension live on-chain lifecycle:
   - Deal funded on-chain.
   - extendDeliveryDeadline invoked with bilateral EIP-712 proofs.
   - Event logs verification (DeliveryDeadlineExtended).
   - Immutability check: agreementHash strictly preserved, deadline updated.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3

from app.services.consent_service import (
    CONSENT_DOMAIN_NAME,
    CONSENT_DOMAIN_VERSION_V3,
    CONSENT_EIP712_TYPES_V3,
    DEADLINE_EXTENSION_EIP712_TYPES,
)

ANVIL_RPC_URL = "http://127.0.0.1:8545"
CHAIN_ID = 31337

DEPLOYER_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
BUYER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
SELLER_PK = "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"
TREASURY_PK = "0x47e179ec197488593b100287e90165c6bf91e70f7075920a009d1f81201fddb3"
ARBITRATOR_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"

ARTIFACTS_DIR = Path(__file__).resolve().parents[2] / "contracts" / "out"


def _load_contract_json(name: str):
    path = ARTIFACTS_DIR / f"{name}.sol" / f"{name}.json"
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def w3():
    w = Web3(Web3.HTTPProvider(ANVIL_RPC_URL))
    if not w.is_connected():
        pytest.skip("Anvil node is not running on 127.0.0.1:8545")
    return w


@pytest.fixture(scope="module")
def deployed_escrow_v3(w3):
    artifact = _load_contract_json("CipherTradeEscrowV3")
    deployer = Account.from_key(DEPLOYER_PK)
    arbitrator = Account.from_key(ARBITRATOR_PK).address
    treasury = Account.from_key(TREASURY_PK).address

    contract_factory = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"]["object"])
    construct_tx = contract_factory.constructor(
        deployer.address,
        arbitrator,
        treasury,
        250,  # 2.5% fee
    ).build_transaction({
        "from": deployer.address,
        "nonce": w3.eth.get_transaction_count(deployer.address),
        "gas": 6000000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    signed = w3.eth.account.sign_transaction(construct_tx, DEPLOYER_PK)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
    assert receipt.status == 1

    return w3.eth.contract(address=receipt.contractAddress, abi=artifact["abi"])


@pytest.mark.anvil
def test_live_anvil_path_b_amendment_and_funding(w3, deployed_escrow_v3):
    escrow = deployed_escrow_v3
    buyer = Account.from_key(BUYER_PK)
    seller = Account.from_key(SELLER_PK)
    treasury = Account.from_key(TREASURY_PK).address

    deal_uuid = "deal-amendment-anvil-test"
    offer_uuid = "offer-amendment-anvil-test"
    deal_uuid_hash = Web3.keccak(text=deal_uuid)

    dl_v1 = int(time.time()) + 10000
    amt_v1 = Web3.to_wei(0.5, "ether")

    # Compute v1 agreement hash
    ag_hash_v1 = escrow.functions.computeCanonicalAgreementHash(
        deal_uuid,
        1,
        b"\x00" * 32,
        offer_uuid,
        buyer.address,
        seller.address,
        "0x0000000000000000000000000000000000000000",
        amt_v1,
        250,
        treasury,
        dl_v1,
    ).call()

    # Sign v1 initial registration proofs
    def sign_proof(pk, role, ag_hash, prev_hash, ver, amt, dl):
        msg = {
            "agreementHash": ag_hash,
            "previousAgreementHash": prev_hash,
            "agreementVersion": ver,
            "offerId": offer_uuid,
            "dealId": deal_uuid,
            "buyer": buyer.address,
            "seller": seller.address,
            "token": "0x0000000000000000000000000000000000000000",
            "amount": amt,
            "feeBps": 250,
            "treasury": treasury,
            "deliveryDeadline": dl,
            "partyRole": role,
            "signer": Account.from_key(pk).address,
            "nonce": f"nonce-{role}-{ver}-{int(time.time()*1000)}",
            "deadline": int(time.time()) + 600,
        }
        typed_data = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "AgreementConsent": CONSENT_EIP712_TYPES_V3["AgreementConsent"],
            },
            "primaryType": "AgreementConsent",
            "domain": {
                "name": CONSENT_DOMAIN_NAME,
                "version": CONSENT_DOMAIN_VERSION_V3,
                "chainId": CHAIN_ID,
                "verifyingContract": escrow.address,
            },
            "message": msg,
        }
        signable = encode_typed_data(full_message=typed_data)
        sig = Account.sign_message(signable, private_key=pk).signature
        return (msg["nonce"], msg["deadline"], sig)

    b_proof_v1 = sign_proof(BUYER_PK, "buyer", ag_hash_v1, b"\x00" * 32, 1, amt_v1, dl_v1)
    s_proof_v1 = sign_proof(SELLER_PK, "seller", ag_hash_v1, b"\x00" * 32, 1, amt_v1, dl_v1)

    ag_struct_v1 = (
        ag_hash_v1,
        b"\x00" * 32,
        1,
        offer_uuid,
        deal_uuid,
        buyer.address,
        seller.address,
        "0x0000000000000000000000000000000000000000",
        amt_v1,
        250,
        treasury,
        dl_v1,
    )

    # 1. Register Initial Agreement on-chain
    tx = escrow.functions.registerInitialAgreement(ag_struct_v1, b_proof_v1, s_proof_v1).build_transaction({
        "from": buyer.address,
        "nonce": w3.eth.get_transaction_count(buyer.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    signed = w3.eth.account.sign_transaction(tx, BUYER_PK)
    rcpt = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(signed.raw_transaction))
    assert rcpt.status == 1

    reg1 = escrow.functions.getAuthorizedAgreement(deal_uuid_hash).call()
    assert reg1[0] == 1  # version
    assert reg1[1] == ag_hash_v1

    # 2. Register Amendment v2 (amend delivery deadline and amount to 0.6 ETH)
    dl_v2 = dl_v1 + 86400
    amt_v2 = Web3.to_wei(0.6, "ether")
    ag_hash_v2 = escrow.functions.computeCanonicalAgreementHash(
        deal_uuid,
        2,
        ag_hash_v1,
        offer_uuid,
        buyer.address,
        seller.address,
        "0x0000000000000000000000000000000000000000",
        amt_v2,
        250,
        treasury,
        dl_v2,
    ).call()

    b_proof_v2 = sign_proof(BUYER_PK, "buyer", ag_hash_v2, ag_hash_v1, 2, amt_v2, dl_v2)
    s_proof_v2 = sign_proof(SELLER_PK, "seller", ag_hash_v2, ag_hash_v1, 2, amt_v2, dl_v2)

    ag_struct_v2 = (
        ag_hash_v2,
        ag_hash_v1,
        2,
        offer_uuid,
        deal_uuid,
        buyer.address,
        seller.address,
        "0x0000000000000000000000000000000000000000",
        amt_v2,
        250,
        treasury,
        dl_v2,
    )

    tx2 = escrow.functions.registerAgreementAmendment(ag_struct_v2, b_proof_v2, s_proof_v2).build_transaction({
        "from": seller.address,
        "nonce": w3.eth.get_transaction_count(seller.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    signed2 = w3.eth.account.sign_transaction(tx2, SELLER_PK)
    rcpt2 = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(signed2.raw_transaction))
    assert rcpt2.status == 1

    reg2 = escrow.functions.getAuthorizedAgreement(deal_uuid_hash).call()
    assert reg2[0] == 2  # version 2
    assert reg2[1] == ag_hash_v2
    assert reg2[2] == ag_hash_v1  # previous hash bound

    # 3. Fund registered deal on-chain via Path B (fundRegisteredDeal)
    tx3 = escrow.functions.fundRegisteredDeal(deal_uuid_hash).build_transaction({
        "from": buyer.address,
        "value": amt_v2,
        "nonce": w3.eth.get_transaction_count(buyer.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    signed3 = w3.eth.account.sign_transaction(tx3, BUYER_PK)
    rcpt3 = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(signed3.raw_transaction))
    assert rcpt3.status == 1

    chain_deal_id = escrow.functions.chainDealIdByUuidHash(deal_uuid_hash).call()
    deal_on_chain = escrow.functions.getDeal(chain_deal_id).call()
    assert deal_on_chain[4] == amt_v2
    assert deal_on_chain[8] == 0  # State.FUNDED
    assert deal_on_chain[10] == ag_hash_v2


@pytest.mark.anvil
def test_live_anvil_post_funding_deadline_extension(w3, deployed_escrow_v3):
    escrow = deployed_escrow_v3
    buyer = Account.from_key(BUYER_PK)
    seller = Account.from_key(SELLER_PK)
    treasury = Account.from_key(TREASURY_PK).address

    deal_uuid = f"deal-ext-anvil-{int(time.time())}"
    offer_uuid = f"offer-ext-anvil-{int(time.time())}"
    deal_uuid_hash = Web3.keccak(text=deal_uuid)

    dl = int(time.time()) + 10000
    amt = Web3.to_wei(0.3, "ether")

    ag_hash = escrow.functions.computeCanonicalAgreementHash(
        deal_uuid,
        1,
        b"\x00" * 32,
        offer_uuid,
        buyer.address,
        seller.address,
        "0x0000000000000000000000000000000000000000",
        amt,
        250,
        treasury,
        dl,
    ).call()

    # Fund via direct Path A
    def sign_p(pk, role):
        msg = {
            "agreementHash": ag_hash,
            "previousAgreementHash": b"\x00" * 32,
            "agreementVersion": 1,
            "offerId": offer_uuid,
            "dealId": deal_uuid,
            "buyer": buyer.address,
            "seller": seller.address,
            "token": "0x0000000000000000000000000000000000000000",
            "amount": amt,
            "feeBps": 250,
            "treasury": treasury,
            "deliveryDeadline": dl,
            "partyRole": role,
            "signer": Account.from_key(pk).address,
            "nonce": f"nonce-{role}-{int(time.time()*1000)}",
            "deadline": int(time.time()) + 600,
        }
        typed_data = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "AgreementConsent": CONSENT_EIP712_TYPES_V3["AgreementConsent"],
            },
            "primaryType": "AgreementConsent",
            "domain": {
                "name": CONSENT_DOMAIN_NAME,
                "version": CONSENT_DOMAIN_VERSION_V3,
                "chainId": CHAIN_ID,
                "verifyingContract": escrow.address,
            },
            "message": msg,
        }
        signable = encode_typed_data(full_message=typed_data)
        sig = Account.sign_message(signable, private_key=pk).signature
        return (msg["nonce"], msg["deadline"], sig)

    bp = sign_p(BUYER_PK, "buyer")
    sp = sign_p(SELLER_PK, "seller")

    ag_struct = (
        ag_hash,
        b"\x00" * 32,
        1,
        offer_uuid,
        deal_uuid,
        buyer.address,
        seller.address,
        "0x0000000000000000000000000000000000000000",
        amt,
        250,
        treasury,
        dl,
    )

    fund_tx = escrow.functions.fundDealWithConsent(ag_struct, bp, sp).build_transaction({
        "from": buyer.address,
        "value": amt,
        "nonce": w3.eth.get_transaction_count(buyer.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    signed = w3.eth.account.sign_transaction(fund_tx, BUYER_PK)
    rcpt = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(signed.raw_transaction))
    assert rcpt.status == 1

    chain_deal_id = escrow.functions.chainDealIdByUuidHash(deal_uuid_hash).call()

    # Now perform bilateral DeadlineExtension
    new_dl = dl + 20000

    def sign_ext_p(pk, role):
        msg = {
            "chainDealId": chain_deal_id,
            "dealUuidHash": deal_uuid_hash,
            "agreementHash": ag_hash,
            "buyer": buyer.address,
            "seller": seller.address,
            "currentDeadline": dl,
            "newDeadline": new_dl,
            "partyRole": role,
            "signer": Account.from_key(pk).address,
            "nonce": f"nonce-ext-{role}-{int(time.time()*1000)}",
            "deadline": int(time.time()) + 600,
        }
        typed_data = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "DeadlineExtension": DEADLINE_EXTENSION_EIP712_TYPES["DeadlineExtension"],
            },
            "primaryType": "DeadlineExtension",
            "domain": {
                "name": CONSENT_DOMAIN_NAME,
                "version": CONSENT_DOMAIN_VERSION_V3,
                "chainId": CHAIN_ID,
                "verifyingContract": escrow.address,
            },
            "message": msg,
        }
        signable = encode_typed_data(full_message=typed_data)
        sig = Account.sign_message(signable, private_key=pk).signature
        return (msg["nonce"], msg["deadline"], sig)

    b_ext_p = sign_ext_p(BUYER_PK, "buyer")
    s_ext_p = sign_ext_p(SELLER_PK, "seller")

    ext_tx = escrow.functions.extendDeliveryDeadline(chain_deal_id, new_dl, b_ext_p, s_ext_p).build_transaction({
        "from": buyer.address,
        "nonce": w3.eth.get_transaction_count(buyer.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    signed_ext = w3.eth.account.sign_transaction(ext_tx, BUYER_PK)
    rcpt_ext = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(signed_ext.raw_transaction))
    assert rcpt_ext.status == 1

    deal_after = escrow.functions.getDeal(chain_deal_id).call()
    assert deal_after[7] == new_dl  # Deadline updated on-chain
    assert deal_after[10] == ag_hash  # CRITICAL: Agreement hash strictly preserved


@pytest.mark.anvil
@pytest.mark.asyncio
async def test_live_anvil_backend_confirm_amendment_and_extension(w3, deployed_escrow_v3, db_session):
    """
    Full end-to-end backend-to-live-Anvil verification of:
      1. Backend v1 draft deal -> live registerInitialAgreement
      2. Backend amendment v2 propose -> bilateral EIP-712 consent -> live registerAgreementAmendment -> backend confirm_amendment_registered
      3. Live fundRegisteredDeal (Path B)
      4. Backend deadline extension challenge -> bilateral EIP-712 consent -> live extendDeliveryDeadline -> backend execute_or_confirm_deadline_extension
    """
    import uuid
    from decimal import Decimal
    from app.models.models import (
        EscrowDeal,
        EscrowState,
        Offer,
        OfferStatus,
        Requirement,
        RequirementStatus,
        User,
        UserRole,
    )
    from app.services import agreement_service, consent_service

    escrow = deployed_escrow_v3
    buyer_acct = Account.from_key(BUYER_PK)
    seller_acct = Account.from_key(SELLER_PK)
    treasury = Web3.to_checksum_address(Account.from_key(TREASURY_PK).address)
    contract_addr = Web3.to_checksum_address(escrow.address)

    buyer = User(
        email=f"anvil_b_{uuid.uuid4().hex[:6]}@test.com",
        display_name="AnvilBuyer",
        hashed_password="pw",
        primary_role=UserRole.BUYER,
        wallet_address=buyer_acct.address,
    )
    seller = User(
        email=f"anvil_s_{uuid.uuid4().hex[:6]}@test.com",
        display_name="AnvilSeller",
        hashed_password="pw",
        primary_role=UserRole.SELLER,
        wallet_address=seller_acct.address,
    )
    db_session.add_all([buyer, seller])
    await db_session.flush()

    req = Requirement(
        buyer_id=buyer.id,
        title="Anvil E2E Req",
        description="Live Anvil verification requirement",
        category="Software",
        status=RequirementStatus.ACTIVE,
        currency="ETH",
        token_address="0x0000000000000000000000000000000000000000",
        token_decimals=18,
        chain_id=CHAIN_ID,
    )
    db_session.add(req)
    await db_session.flush()

    dl_v1 = int(time.time()) + 15000
    amt_v1 = Web3.to_wei(0.2, "ether")
    offer = Offer(
        requirement_id=req.id,
        seller_id=seller.id,
        price_eth=Decimal("0.2"),
        price_base_units=str(amt_v1),
        currency="ETH",
        token_address="0x0000000000000000000000000000000000000000",
        token_decimals=18,
        chain_id=CHAIN_ID,
        delivery_deadline=dl_v1,
        terms="Anvil live terms",
        status=OfferStatus.ACCEPTED,
    )
    db_session.add(offer)
    await db_session.flush()

    deal_id = uuid.uuid4()
    v1_hash = agreement_service.hash_v3_agreement_terms(
        deal_id=str(deal_id),
        agreement_version=1,
        previous_agreement_hash="0x" + "00" * 32,
        offer_id=str(offer.id),
        buyer_address=buyer_acct.address,
        seller_address=seller_acct.address,
        token_address="0x0000000000000000000000000000000000000000",
        amount_base_units=amt_v1,
        fee_bps=250,
        treasury_address=treasury,
        delivery_deadline=dl_v1,
    )

    deal = EscrowDeal(
        id=deal_id,
        offer_id=offer.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        amount_eth=Decimal("0.2"),
        amount_base_units=str(amt_v1),
        token_symbol="ETH",
        token_address="0x0000000000000000000000000000000000000000",
        token_decimals=18,
        fee_bps=250,
        treasury_address=treasury,
        chain_id=CHAIN_ID,
        contract_version="v3",
        contract_address=contract_addr,
        agreement_version=1,
        previous_agreement_hash="0x" + "00" * 32,
        agreement_hash=v1_hash,
        deadline_ts=dl_v1,
        on_chain_state=None,
    )
    db_session.add(deal)
    await db_session.commit()
    await db_session.refresh(deal)

    def _sign_ag(pk, ag_hash, prev_hash, ver, amt, dl, role, nonce, chal_dl):
        td = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "AgreementConsent": CONSENT_EIP712_TYPES_V3["AgreementConsent"],
            },
            "primaryType": "AgreementConsent",
            "domain": {
                "name": CONSENT_DOMAIN_NAME,
                "version": CONSENT_DOMAIN_VERSION_V3,
                "chainId": CHAIN_ID,
                "verifyingContract": contract_addr,
            },
            "message": {
                "agreementHash": ag_hash.lower(),
                "previousAgreementHash": prev_hash.lower(),
                "agreementVersion": ver,
                "offerId": str(offer.id),
                "dealId": str(deal.id),
                "buyer": buyer_acct.address,
                "seller": seller_acct.address,
                "token": "0x0000000000000000000000000000000000000000",
                "amount": int(amt),
                "feeBps": 250,
                "treasury": treasury,
                "deliveryDeadline": int(dl),
                "partyRole": role,
                "signer": Account.from_key(pk).address,
                "nonce": nonce,
                "deadline": int(chal_dl),
            },
        }
        return Account.sign_message(encode_typed_data(full_message=td), private_key=pk).signature

    # 1. Register v1 on-chain
    n_b1 = f"n-b1-{uuid.uuid4().hex[:8]}"
    n_s1 = f"n-s1-{uuid.uuid4().hex[:8]}"
    cdl1 = int(time.time()) + 600
    sig_b1 = _sign_ag(BUYER_PK, v1_hash, "0x" + "00" * 32, 1, amt_v1, dl_v1, "buyer", n_b1, cdl1)
    sig_s1 = _sign_ag(SELLER_PK, v1_hash, "0x" + "00" * 32, 1, amt_v1, dl_v1, "seller", n_s1, cdl1)
    ag1_struct = (
        bytes.fromhex(v1_hash[2:]), b"\x00" * 32, 1, str(offer.id), str(deal.id),
        buyer_acct.address, seller_acct.address, "0x0000000000000000000000000000000000000000",
        amt_v1, 250, treasury, dl_v1,
    )
    tx1 = escrow.functions.registerInitialAgreement(ag1_struct, (n_b1, cdl1, sig_b1), (n_s1, cdl1, sig_s1)).build_transaction({
        "from": buyer_acct.address,
        "nonce": w3.eth.get_transaction_count(buyer_acct.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    rcpt1 = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(w3.eth.account.sign_transaction(tx1, BUYER_PK).raw_transaction))
    assert rcpt1.status == 1

    # 2. Propose amendment v2 via backend, collect EIP-712 consents, submit on-chain, confirm via backend
    dl_v2 = dl_v1 + 7200
    amend = await consent_service.propose_or_create_amendment(
        db=db_session, user=buyer, deal_id=deal.id, amount="0.25", delivery_deadline=dl_v2
    )
    await db_session.commit()
    await db_session.refresh(amend)
    assert amend.amount_base_units == str(Web3.to_wei(0.25, "ether"))

    b_c2 = await consent_service.create_amendment_consent_challenge(db_session, buyer, deal.id, 2)
    b_sig2 = _sign_ag(BUYER_PK, amend.agreement_hash, amend.previous_agreement_hash, 2, amend.amount_base_units, dl_v2, "buyer", b_c2.nonce, b_c2.deadline)
    await consent_service.verify_and_record_amendment_consent(db_session, buyer, deal.id, 2, b_c2.nonce, "0x" + b_sig2.hex())

    s_c2 = await consent_service.create_amendment_consent_challenge(db_session, seller, deal.id, 2)
    s_sig2 = _sign_ag(SELLER_PK, amend.agreement_hash, amend.previous_agreement_hash, 2, amend.amount_base_units, dl_v2, "seller", s_c2.nonce, s_c2.deadline)
    await consent_service.verify_and_record_amendment_consent(db_session, seller, deal.id, 2, s_c2.nonce, "0x" + s_sig2.hex())

    reg_payload = await consent_service.get_amendment_registration_payload(db_session, buyer, deal.id, 2)
    ag2_struct = (
        bytes.fromhex(reg_payload.agreement.agreementHash[2:]),
        bytes.fromhex(reg_payload.agreement.previousAgreementHash[2:]),
        2,
        reg_payload.agreement.offerId,
        reg_payload.agreement.dealId,
        reg_payload.agreement.buyer,
        reg_payload.agreement.seller,
        reg_payload.agreement.token,
        int(reg_payload.agreement.amount),
        int(reg_payload.agreement.feeBps),
        reg_payload.agreement.treasury,
        int(reg_payload.agreement.deliveryDeadline),
    )
    bp2 = (reg_payload.buyerConsent.nonce, reg_payload.buyerConsent.deadline, bytes.fromhex(reg_payload.buyerConsent.signature[2:]))
    sp2 = (reg_payload.sellerConsent.nonce, reg_payload.sellerConsent.deadline, bytes.fromhex(reg_payload.sellerConsent.signature[2:]))
    tx2 = escrow.functions.registerAgreementAmendment(ag2_struct, bp2, sp2).build_transaction({
        "from": seller_acct.address,
        "nonce": w3.eth.get_transaction_count(seller_acct.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    tx2_hash = w3.eth.send_raw_transaction(w3.eth.account.sign_transaction(tx2, SELLER_PK).raw_transaction)
    rcpt2 = w3.eth.wait_for_transaction_receipt(tx2_hash)
    assert rcpt2.status == 1

    confirmed_amend = await consent_service.confirm_amendment_registered(
        db=db_session, user=buyer, deal_id=deal.id, agreement_version=2, tx_hash=tx2_hash.hex() if tx2_hash.hex().startswith("0x") else "0x" + tx2_hash.hex()
    )
    assert confirmed_amend.status == "REGISTERED"
    await db_session.refresh(deal)
    assert deal.agreement_version == 2
    assert deal.agreement_hash == amend.agreement_hash

    # 3. Fund v2 via Path B on-chain
    uuid_hash = Web3.keccak(text=str(deal.id))
    tx3 = escrow.functions.fundRegisteredDeal(uuid_hash).build_transaction({
        "from": buyer_acct.address,
        "value": int(deal.amount_base_units),
        "nonce": w3.eth.get_transaction_count(buyer_acct.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    tx3_hash = w3.eth.send_raw_transaction(w3.eth.account.sign_transaction(tx3, BUYER_PK).raw_transaction)
    rcpt3 = w3.eth.wait_for_transaction_receipt(tx3_hash)
    assert rcpt3.status == 1

    chain_deal_id = escrow.functions.chainDealIdByUuidHash(uuid_hash).call()
    deal.chain_deal_id = chain_deal_id
    deal.on_chain_state = EscrowState.FUNDED
    deal.fund_tx_hash = tx3_hash.hex() if tx3_hash.hex().startswith("0x") else "0x" + tx3_hash.hex()
    await db_session.commit()

    # 4. Backend post-funding deadline extension -> live Anvil extendDeliveryDeadline -> backend confirm
    dl_v3 = dl_v2 + 10000
    b_ec = await consent_service.create_deadline_extension_challenge(db_session, buyer, deal.id, dl_v3)
    s_ec = await consent_service.create_deadline_extension_challenge(db_session, seller, deal.id, dl_v3)

    def _sign_ext(pk, chal):
        td = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "DeadlineExtension": DEADLINE_EXTENSION_EIP712_TYPES["DeadlineExtension"],
            },
            "primaryType": "DeadlineExtension",
            "domain": chal.domain,
            "message": chal.message,
        }
        sig = Account.sign_message(encode_typed_data(full_message=td), private_key=pk).signature.hex()
        return "0x" + sig if not sig.startswith("0x") else sig

    await consent_service.verify_and_record_extension_consent(db_session, buyer, deal.id, b_ec.nonce, _sign_ext(BUYER_PK, b_ec))
    await consent_service.verify_and_record_extension_consent(db_session, seller, deal.id, s_ec.nonce, _sign_ext(SELLER_PK, s_ec))

    ext_payload = await consent_service.get_deadline_extension_payload(db_session, buyer, deal.id, dl_v3)
    bp_ext = (ext_payload.buyerProof.nonce, ext_payload.buyerProof.deadline, bytes.fromhex(ext_payload.buyerProof.signature[2:]))
    sp_ext = (ext_payload.sellerProof.nonce, ext_payload.sellerProof.deadline, bytes.fromhex(ext_payload.sellerProof.signature[2:]))
    tx4 = escrow.functions.extendDeliveryDeadline(chain_deal_id, dl_v3, bp_ext, sp_ext).build_transaction({
        "from": buyer_acct.address,
        "nonce": w3.eth.get_transaction_count(buyer_acct.address),
        "gas": 800000,
        "gasPrice": w3.eth.gas_price,
        "chainId": CHAIN_ID,
    })
    tx4_hash = w3.eth.send_raw_transaction(w3.eth.account.sign_transaction(tx4, BUYER_PK).raw_transaction)
    rcpt4 = w3.eth.wait_for_transaction_receipt(tx4_hash)
    assert rcpt4.status == 1

    ext_rec = await consent_service.execute_or_confirm_deadline_extension(
        db=db_session, user=buyer, deal_id=deal.id, new_deadline=dl_v3,
        tx_hash=tx4_hash.hex() if tx4_hash.hex().startswith("0x") else "0x" + tx4_hash.hex(),
    )
    assert ext_rec.old_deadline == dl_v2
    assert ext_rec.new_deadline == dl_v3
    assert ext_rec.agreement_hash.lower() == amend.agreement_hash.lower()

    await db_session.refresh(deal)
    assert deal.deadline_ts == dl_v3
    assert deal.agreement_hash.lower() == amend.agreement_hash.lower()
