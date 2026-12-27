"""Refund claims: both kinds, the amount options, the lifecycle and the Odoo booking."""

from decimal import Decimal
from unittest.mock import patch

import psycopg2.errors

from odoo import fields
from odoo.addons.payment import utils as payment_utils
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from ..bsv_core import amounts as core_amounts
from ..models import payment_bsv_refund as refund_module
from .mock_chain import make_tx
from .test_admin import AdminCase
from .test_key_setup import TPUB0, XPUB0, receive_addresses

CUSTOMER_ADDRESS = receive_addresses(XPUB0)[12]
OTHER_ADDRESS = receive_addresses(XPUB0)[13]


class RefundCase(AdminCase):
    """A main-network payment of 10.00 at 10,000 per BSV: 100,000 satoshis."""

    def setUp(self):
        super().setUp()
        self.rates = {"USD": "10000"}
        self.enterContext(patch.object(
            type(self.env["payment.bsv.rate"]), "get_rate_info", self._fake_rate))
        self.Claim = self.env["payment.bsv.refund"]

    def _fake_rate(self, provider, code, key_set=None):
        # Like the real function: no rate before a wallet key is set up.
        if not (provider.bsv_key_id if key_set is None else key_set):
            return None, None, None
        rate = self.rates.get(code)
        if not rate:
            return None, None, None
        return Decimal(rate), "coingecko", fields.Datetime.now()

    # -- payments --------------------------------------------------------------------------

    def settled(self, sats=100000, **extra):
        """A settled payment with a done Odoo transaction and an Odoo payment."""
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(
            invoices=customer_invoice, rate="10000", rate_source="coingecko", **extra)
        self.pay(invoice.address, sats, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual((invoice.status, invoice.transaction_id.state), ("settled", "done"))
        self.assertTrue(invoice.transaction_id.payment_id)
        return invoice

    def partial(self, sats=40000):
        """Part paid, then expired: Expired + Paid partial, the transaction cancelled."""
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(invoice.address, sats, confirmed=True)
        self.run_check()
        self.run_check(16 * 60)
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_partial"))
        return invoice

    def over(self, held=False):
        """Settled with more money than the order: done, or held for a posted point of sale order."""
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(invoice.address, 150000, confirmed=True)
        if held:
            patcher = patch.object(type(invoice), "_bsv_pos_closed", lambda record: True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_check()
        self.process()
        self.assertEqual((invoice.status, invoice.exception, invoice.held),
                         ("settled", "paid_over", "pos_closed" if held else "none"))
        self.assertEqual(invoice.transaction_id.state, "pending" if held else "done")
        return invoice

    def refund_wizard(self, invoice, user=None, amount=None):
        payment = invoice.transaction_id.payment_id
        wizard = self.env["payment.refund.wizard"].with_user(user or self.env.user).with_context(
            active_id=payment.id).create({})
        if amount is not None:
            wizard.amount_to_refund = amount
        return wizard

    def message(self, text):
        """A state message of a refund transaction: the text with the prefix."""
        return "Bitcoin SV: " + self.tr(text)

    def new_claim(self, invoice, option="rate_then", **kwargs):
        return self.Claim._bsv_create_claim(invoice, "unbooked", option, **kwargs)

    def tr(self, text):
        """A text of the module in the language of the test."""
        return self.env._(text)

    def refusal(self, call, *args, **kwargs):
        """The text of the UserError that a call raises."""
        try:
            call(*args, **kwargs)
        except UserError as error:
            return str(error.args[0])
        raise AssertionError("The call did not fail.")

    def auto_approved(self, claim):
        """Whether the address alone approves the claim: an unbooked claim in BSV, with a height."""
        in_bsv = claim.option in ("overpaid", "rate_then", "current_rate") or (
            claim.option == "custom" and claim.custom_currency == "BSV")
        return claim.kind == "unbooked" and in_bsv and bool(self.chain_row("main").agreed_height)

    def address_in(self, claim, address=CUSTOMER_ADDRESS):
        expected = "approved" if self.auto_approved(claim) else "address_received"
        claim._bsv_submit_address(address)
        self.assertEqual(claim.state, expected)

    def approve(self, claim):
        """Click Approve when the claim waits for it."""
        if claim.state == "address_received":
            claim.with_user(self.manager).action_approve()
        self.assertEqual(claim.state, "approved")

    def send(self, claim, confirmed=False, sats=None, mark=True, internal=False):
        """The merchant pays from a wallet. The check finds the payment by itself.

        A payment from an outside wallet waits for "Mark as already paid"; one that spends the
        shop's own recorded outputs moves on by itself.
        """
        extra = {}
        if internal:
            output = claim.invoice_id.output_ids[:1]
            extra["parent"] = (output.txid, output.vout)
        tx = self.pay(claim.refund_address, int(sats or claim.sats_due), confirmed=confirmed, **extra)
        self.run_check()
        if mark and claim.state == "approved" and claim.txid:
            claim.with_user(self.manager).action_mark_paid()
        if confirmed:
            self.run_check()
        return tx

    def close(self, claim):
        claim.state = "cancelled"
        self.env.flush_all()


@tagged("post_install", "-at_install", "payment_bsv")
class TestBookedClaims(RefundCase):

    def test_a_full_refund_creates_a_claim_for_each_option(self):
        invoice = self.settled()
        self.rates["USD"] = "20000"
        for option, sats, fiat, rate in (
                ("fiat", 0, 10.0, False), ("rate_then", 100000, 10.0, "10000"),
                ("current_rate", 50000, 10.0, "20000")):
            self.provider.bsv_refund_variant = option
            self.refund_wizard(invoice, self.manager).action_refund()
            self.env.invalidate_all()
            claim = invoice.refund_ids.filtered(lambda c: c.state == "waiting_address")
            self.assertEqual((claim.kind, claim.option, claim.sats_due, claim.fiat_amount),
                             ("booked", option, sats, fiat))
            self.assertEqual(claim.rate, rate)
            refund_tx = claim.transaction_id
            self.assertEqual((refund_tx.operation, refund_tx.state, refund_tx.amount),
                             ("refund", "pending", -10.0))
            self.assertTrue(refund_tx.reference.startswith("R-"))
            self.assertEqual(refund_tx.state_message, self.message(refund_module.CREATED_TEXT))
            self.assertEqual(refund_tx.bsv_refund_link, claim.claim_url)
            self.assertIn("/payment/bsv/refund/%s?access_token=" % claim.id, refund_tx.bsv_refund_link)
            claim.with_user(self.manager).action_cancel_claim()
            self.assertEqual(claim.state, "cancelled")
            self.assertEqual(refund_tx.state, "cancel")

    def test_the_fiat_option_is_fixed_at_approval_at_the_rate_of_that_moment(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        self.assertEqual((claim.option, claim.sats_due), ("fiat", 0))
        self.address_in(claim)
        self.rates["USD"] = "25000"
        self.approve(claim)
        self.assertEqual((claim.sats_due, claim.rate, claim.rate_source), (40000, "25000", "coingecko"))
        self.assertEqual(claim.approved_height, self.chain_row("main").agreed_height)

    def test_a_smaller_amount_is_a_custom_amount_in_the_order_currency(self):
        invoice = self.settled()
        self.provider.bsv_refund_variant = "rate_then"
        self.refund_wizard(invoice, amount=4.0).action_refund()
        claim = invoice.refund_ids
        self.assertEqual((claim.option, claim.custom_currency, claim.custom_amount, claim.fiat_amount),
                         ("custom", "USD", "4.00", 4.0))
        self.assertEqual((claim.deduction, claim.transaction_id.amount), (0, -4.0))
        self.address_in(claim)
        self.approve(claim)
        self.assertEqual(claim.sats_due, 40000)

    def test_the_last_refund_of_what_is_left_is_a_full_refund(self):
        invoice = self.settled()
        self.provider.bsv_refund_variant = "rate_then"
        source = invoice.transaction_id
        for _ in range(2):
            source._create_child_transaction(3.3, is_refund=True, state="done")
        # 10.00 less 2 x 3.30 leaves 3.40, also where floats would give 3.4000000000000004.
        last = source._create_child_transaction(3.4, is_refund=True)
        claim = last._bsv_create_booked_claim()
        self.assertEqual((claim.option, claim.kind), ("rate_then", "booked"))

    def test_the_odoo_refund_wizard_has_no_bitcoin_sv_fields(self):
        wizard = self.env["payment.refund.wizard"]
        for name in ("bsv_refund_option", "bsv_deduction", "bsv_is_partial", "bsv_is_bsv"):
            self.assertNotIn(name, wizard._fields)
        arch = self.env["payment.refund.wizard"].get_view(view_type="form")["arch"]
        self.assertNotIn("bsv_", arch)
        self.assertNotIn("Refund in process", arch)

    def test_the_deduction_of_the_refund_dialog_is_checked(self):
        invoice = self.partial()
        dialog = self.env["payment.bsv.refund.dialog"].create(
            {"invoice_id": invoice.id, "option": "rate_then", "deduction": 101})
        self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.PERCENT_TEXT))
        dialog.deduction = 100
        self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.ZERO_TEXT))
        self.assertFalse(invoice.refund_ids)
        dialog.deduction = 10
        claim = self.Claim.browse(dialog.action_confirm()["res_id"])
        self.assertEqual((claim.sats_due, claim.deduction), (36000, 10.0))

    def test_an_open_claim_is_opened_instead_of_creating_another(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        wizard = self.refund_wizard(invoice)
        self.assertEqual(wizard.bsv_open_claim_id, claim)
        action = wizard.action_refund()
        self.assertEqual((action["res_model"], action["res_id"]), ("payment.bsv.refund", claim.id))
        self.assertEqual(len(invoice.refund_ids), 1)
        self.assertEqual(
            self.env["payment.transaction"].search_count([("source_transaction_id", "=", invoice.transaction_id.id)]), 1)

    def test_a_refusal_sets_the_refund_transaction_to_error_with_its_reason(self):
        invoice = self.settled()
        self.rates.clear()
        self.provider.bsv_refund_variant = "current_rate"
        self.refund_wizard(invoice).action_refund()
        child = self.env["payment.transaction"].search(
            [("source_transaction_id", "=", invoice.transaction_id.id)])
        self.assertEqual((child.state, len(invoice.refund_ids)), ("error", 0))
        self.assertEqual(
            child.state_message,
            "Bitcoin SV: " + self.tr(refund_module.NO_RATE_TEXT) % "BSV_USD")
        self.assertFalse(child.bsv_refund_link)

    def test_an_active_refund_error_is_raised_as_a_validation_error(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        child = self.env["payment.transaction"].create({
            "provider_id": self.provider.id, "payment_method_id": invoice.transaction_id.payment_method_id.id,
            "amount": -10.0, "currency_id": invoice.currency_id.id, "operation": "refund",
            "source_transaction_id": invoice.transaction_id.id, "reference": "R-OTHER",
            "partner_id": invoice.transaction_id.partner_id.id})
        with self.assertRaises(ValidationError) as caught:
            child._send_refund_request()
        self.assertEqual(
            caught.exception.args[0], "Bitcoin SV: " + self.tr(refund_module.ACTIVE_TEXT))
        self.assertEqual(claim.state, "waiting_address")

    def test_any_other_error_goes_up(self):
        invoice = self.settled()
        with patch.object(type(self.Claim), "_bsv_create_claim", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                self.refund_wizard(invoice).action_refund()
        self.assertFalse(invoice.refund_ids)

    def test_done_gives_an_outbound_odoo_payment_after_one_confirmation(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        refund_tx = claim.transaction_id
        self.address_in(claim)
        self.process()
        self.assertEqual(refund_tx.state_message, self.message("Awaiting Approval"))
        self.approve(claim)
        self.process()
        self.assertEqual(refund_tx.state_message, self.message("Awaiting Payment"))
        tx = self.send(claim)
        self.process()
        self.assertEqual((claim.state, claim.txid), ("sent", tx.txid))
        self.assertEqual(refund_tx.state, "pending")
        self.assertEqual(refund_tx.state_message, self.message("In Progress"))
        self.assertFalse(refund_tx.payment_id)
        self.mc.main.mine()
        self.run_check()
        self.process()
        self.assertEqual(claim.state, "done")
        self.assertEqual(refund_tx.state, "done")
        self.assertEqual(refund_tx.state_message, self.message("Completed"))
        payment = refund_tx.payment_id
        self.assertEqual((payment.payment_type, payment.amount, payment.state), ("outbound", 10.0, "paid"))
        self.assertEqual(claim.paid_output_ids.mapped("txid"), [tx.txid])
        self.assertEqual(invoice.refunded_sats, 100000)
        self.assertFalse(invoice.bsv_can_refund)
        self.assertFalse(invoice.bsv_can_settle)

    def test_a_cancelled_claim_cancels_the_refund_transaction_with_its_step_text(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        claim.with_user(self.manager).action_cancel_claim()
        self.assertEqual(claim.transaction_id.state, "cancel")
        self.assertEqual(
            claim.transaction_id.state_message,
            self.message("Cancelled"))

    def test_a_second_booked_claim_is_capped_at_the_value_left(self):
        invoice = self.settled()
        self.Claim.create({
            "invoice_id": invoice.id, "kind": "booked", "option": "custom",
            "sats_due": 20000, "state": "done", "txid": "ab" * 32})
        claim = self.Claim._bsv_create_claim(
            invoice, "booked", "rate_then", odoo_amount=6.0, before_amount=6.0)
        self.assertEqual((claim.sats_due, claim.fiat_amount), (60000, 6.0))

    def test_a_full_booked_refund_of_an_accepted_overpayment_returns_only_the_order(self):
        invoice = self.make_payment(
            invoices=self.make_customer_invoice(), rate="10000", rate_source="coingecko")
        self.pay(invoice.address, 150000, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual(invoice.transaction_id.state, "done")
        self.provider.bsv_refund_variant = "rate_then"
        self.refund_wizard(invoice, self.manager).action_refund()
        self.env.invalidate_all()
        claim = invoice.refund_ids
        self.assertEqual((claim.kind, claim.option, claim.sats_due, claim.fiat_amount),
                         ("booked", "rate_then", 100000, 10.0))
        self.assertEqual(claim.transaction_id.amount, -10.0)


@tagged("post_install", "-at_install", "payment_bsv")
class TestUnbookedClaims(RefundCase):

    def test_unbooked_from_expired_paid_partial(self):
        invoice = self.partial()
        self.assertTrue(invoice.bsv_can_refund)
        keys = [key for key, _label, _text in self.Claim._bsv_options(invoice)]
        self.assertEqual(keys, ["rate_then", "current_rate", "fiat", "custom"])
        action = invoice.with_user(self.manager).action_bsv_refund()
        dialog = self.env["payment.bsv.refund.dialog"].with_user(self.manager).browse(action["res_id"])
        self.assertEqual(dialog.option, "rate_then")
        self.assertIn("0.00040000 BSV", dialog.options)
        self.assertIn("The crypto currency price, at the rate the invoice got paid.", dialog.options)
        result = dialog.action_confirm()
        claim = self.Claim.browse(result["res_id"])
        self.assertEqual((claim.kind, claim.option, claim.sats_due, claim.state, claim.transaction_id.id),
                         ("unbooked", "rate_then", 40000, "waiting_address", False))
        self.assertTrue(invoice.unusual)
        # The Refund button opens the active refund instead of a second one.
        self.assertTrue(invoice.bsv_can_refund)
        again = invoice.with_user(self.manager).action_bsv_refund()
        self.assertEqual((again["res_model"], again["res_id"]), ("payment.bsv.refund", claim.id))
        self.assertEqual(self.refusal(self.new_claim, invoice), self.tr(refund_module.ACTIVE_TEXT))

    def test_a_payment_that_is_still_running_offers_no_refund(self):
        for confirmed, sats, status in ((True, 40000, "new"), (False, 100000, "processing")):
            invoice = self.make_payment(rate="10000", rate_source="coingecko")
            self.pay(invoice.address, sats, confirmed=confirmed)
            self.run_check()
            self.assertEqual(invoice.status, status)
            self.assertTrue(invoice.received_sats)
            self.assertFalse(invoice.bsv_can_refund)
            self.assertEqual(self.Claim._bsv_options(invoice), [])
            self.assertEqual(self.refusal(self.new_claim, invoice), self.tr(refund_module.NOT_AVAILABLE_TEXT))
            self.assertEqual(self.refusal(invoice.with_user(self.manager).action_bsv_refund),
                             self.tr(refund_module.NOT_AVAILABLE_TEXT))
            dialog = self.env["payment.bsv.refund.dialog"].create(
                {"invoice_id": invoice.id, "option": "rate_then"})
            self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.NOT_AVAILABLE_TEXT))
            self.assertFalse(invoice.refund_ids)

    def test_an_unconfirmed_overpayment_offers_no_refund_until_it_settles(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(invoice.address, 150000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception), ("processing", "paid_over"))
        self.assertFalse(invoice.bsv_can_refund)
        self.assertEqual(self.Claim._bsv_options(invoice), [])
        self.assertEqual(self.refusal(self.new_claim, invoice, "overpaid"),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        dialog = self.env["payment.bsv.refund.dialog"].create(
            {"invoice_id": invoice.id, "option": "overpaid"})
        self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.assertFalse(invoice.refund_ids)
        self.mc.main.mine()
        self.run_check(60)
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("settled", "paid_over"))
        self.assertTrue(invoice.bsv_can_refund)
        self.assertEqual(self.Claim._bsv_options(invoice)[0][0], "overpaid")

    def assert_nothing_settled_to_refund(self, invoice):
        """Only money that is paid and settled is refunded: no button, no amount option, no claim."""
        self.assertTrue(invoice.received_sats)
        self.assertEqual(invoice.settled_sats, 0)
        self.assertFalse(invoice.bsv_can_refund)
        self.assertNotIn("rate_then", [o[0] for o in self.Claim._bsv_options(invoice)])
        for option in ("rate_then", "current_rate", "fiat"):
            self.assertEqual(self.refusal(self.new_claim, invoice, option),
                             self.tr(refund_module.NO_PAYMENTS_TEXT))
        self.assertEqual(self.refusal(invoice.with_user(self.manager).action_bsv_refund),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        dialog = self.env["payment.bsv.refund.dialog"].create({"invoice_id": invoice.id, "option": "rate_then"})
        self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.assertFalse(invoice.refund_ids)

    def test_an_invalid_payment_with_no_confirmation_offers_no_refund_until_a_block_settles_it(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        self.run_check((15 + 1440) * 60)
        self.assertEqual(invoice.status, "invalid")
        # The unsettled money is still watched, or the settled total would never move.
        self.assertTrue(invoice.watching)
        self.assert_nothing_settled_to_refund(invoice)
        self.mc.main.mine()
        self.run_check(600)
        self.assertEqual((invoice.status, invoice.settled_sats), ("invalid", 100000))
        self.assertTrue(invoice.bsv_can_refund)
        self.assertEqual(self.Claim._bsv_options(invoice)[0][:2], ("rate_then", "0.00100000 BSV"))
        self.assertEqual(self.new_claim(invoice, "rate_then").sats_due, 100000)

    def test_an_expired_payment_paid_late_with_unconfirmed_money_offers_no_refund_until_it_settles(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.run_check(16 * 60)
        self.pay(invoice.address, 150000)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertTrue(invoice.watching)
        self.assert_nothing_settled_to_refund(invoice)
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception, invoice.settled_sats),
                         ("expired", "paid_late", 150000))
        self.assertTrue(invoice.bsv_can_refund)
        self.assertEqual(self.Claim._bsv_options(invoice)[0][:2], ("rate_then", "0.00150000 BSV"))

    def test_unconfirmed_extra_money_after_settled_is_offered_only_once_it_settles(self):
        invoice = self.settled()
        self.pay(invoice.address, 10000)
        self.run_check(600)
        self.process()
        self.assertEqual((invoice.status, invoice.exception, invoice.received_sats, invoice.settled_sats),
                         ("settled", "none", 110000, 100000))
        self.assertFalse(invoice.bsv_can_refund)
        self.assertEqual(self.Claim._bsv_options(invoice), [])
        self.assertTrue(invoice.watching)
        self.mc.main.mine()
        self.run_check(600)
        self.process()
        self.assertEqual(invoice.settled_sats, 110000)
        self.assertTrue(invoice.bsv_can_refund)
        self.assertEqual([o[0] for o in self.Claim._bsv_options(invoice)], ["custom"])

    def test_unbooked_from_paid_over_offers_the_overpaid_amount(self):
        invoice = self.over()
        self.assertEqual(self.Claim._bsv_options(invoice)[0][0], "overpaid")
        self.assertEqual(self.Claim._bsv_options(invoice)[0][1], "0.00050000 BSV")
        claim = self.new_claim(invoice, "overpaid")
        self.assertEqual((claim.sats_due, claim.rate), (50000, "10000"))

    def test_a_done_paid_over_transaction_offers_only_the_overpaid_amount(self):
        invoice = self.over()
        self.assertTrue(invoice.bsv_can_refund)
        self.assertEqual([o[0] for o in self.Claim._bsv_options(invoice)], ["overpaid"])
        dialog = self.env["payment.bsv.refund.dialog"].create({"invoice_id": invoice.id, "option": "rate_then"})
        self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.NOT_AVAILABLE_TEXT))

    def test_money_that_arrives_after_settled_is_returned_with_a_custom_amount_only(self):
        invoice = self.settled()
        self.assertFalse(invoice.bsv_can_refund)
        self.pay(invoice.address, 10000, confirmed=True)
        self.run_check(600)
        self.process()
        self.assertEqual((invoice.status, invoice.exception, invoice.transaction_id.state),
                         ("settled", "none", "done"))
        self.assertEqual(invoice.received_sats, 110000)
        self.assertTrue(invoice.bsv_can_refund)
        self.assertEqual([o[0] for o in self.Claim._bsv_options(invoice)], ["custom"])
        dialog = self.env["payment.bsv.refund.dialog"].create({"invoice_id": invoice.id})
        self.assertEqual((dialog.option, dialog.custom_amount), ("custom", "1.00"))
        other = self.env["payment.bsv.refund.dialog"].create({"invoice_id": invoice.id, "option": "rate_then"})
        self.assertEqual(self.refusal(other.action_confirm), self.tr(refund_module.NOT_AVAILABLE_TEXT))
        dialog.write({"custom_currency": "BSV", "custom_amount": "0.0001"})
        dialog.action_confirm()
        claim = invoice.refund_ids
        self.assertEqual((claim.kind, claim.option, claim.sats_due, claim.covered_sats),
                         ("unbooked", "custom", 10000, 10000))
        self.address_in(claim)
        self.send(claim, confirmed=True)
        self.process()
        self.assertEqual(claim.state, "done")
        self.assertFalse(invoice.bsv_can_refund)
        self.assertEqual(invoice.transaction_id.state, "done")
        self.assertEqual(self.Claim._bsv_extra_after_settled(invoice), 0)

    def test_a_custom_claim_after_settled_in_the_order_currency_covers_only_the_extra_money(self):
        invoice = self.settled()
        self.pay(invoice.address, 10000, confirmed=True)
        self.run_check(600)
        self.process()
        claim = self.new_claim(invoice, "custom", custom_amount="50", custom_currency="USD")
        self.assertEqual(claim.covered_sats, 10000)

    def test_a_returned_overpayment_is_not_offered_again_but_a_later_one_is(self):
        invoice = self.over()
        claim = self.new_claim(invoice, "overpaid", deduction=10)
        self.assertEqual((claim.overpaid_sats, claim.sats_due), (50000, 45000))
        self.assertTrue(claim.state == "waiting_address")
        claim.state = "done"
        self.env.flush_all()
        self.assertFalse(invoice.bsv_can_refund)
        options = self.Claim._bsv_options(invoice)
        self.assertEqual([(o[0], o[1]) for o in options], [("overpaid", "0.00000000 BSV")])
        self.assertEqual(self.refusal(self.new_claim, invoice, "overpaid"), self.tr(refund_module.OVERPAID_TEXT))
        self.pay(invoice.address, 30000, confirmed=True)
        self.run_check(600)
        self.process()
        self.assertTrue(invoice.bsv_can_refund)
        options = self.Claim._bsv_options(invoice)
        self.assertEqual([(o[0], o[1]) for o in options], [("overpaid", "0.00030000 BSV")])

    def returned_in_full(self, option, **kwargs):
        """A held payment of 150,000 satoshis whose refund of the whole value paid is done."""
        invoice = self.over(held=True)
        self.assertEqual(invoice.held, "pos_closed")
        claim = self.new_claim(invoice, option, **kwargs)
        self.address_in(claim)
        self.approve(claim)
        self.send(claim, confirmed=True)
        self.process()
        self.assertEqual(claim.state, "done")
        return invoice, claim

    def test_a_held_payment_refunded_in_full_at_a_higher_rate_is_released(self):
        self.rates["USD"] = "12000"
        invoice, claim = self.returned_in_full("current_rate")
        self.assertEqual((claim.sats_due, claim.covered_sats), (125000, 150000))
        self.assertEqual(invoice.refunded_sats, invoice.received_sats)
        self.assertFalse(invoice.bsv_can_refund)
        self.assertEqual((invoice.held, invoice.odoo_target, invoice.transaction_id.state),
                         ("none", "cancel", "cancel"))

    def test_a_held_payment_refunded_in_full_with_a_deduction_is_released(self):
        invoice, claim = self.returned_in_full("rate_then", deduction=1)
        self.assertEqual((claim.sats_due, claim.covered_sats), (148500, 150000))
        self.assertEqual((invoice.held, invoice.odoo_target, invoice.transaction_id.state),
                         ("none", "cancel", "cancel"))

    def test_a_held_payment_refunded_in_the_order_currency_is_released(self):
        invoice, claim = self.returned_in_full("fiat")
        self.assertEqual(claim.covered_sats, 150000)
        self.assertEqual((invoice.held, invoice.transaction_id.state), ("none", "cancel"))

    def test_a_refund_of_only_the_overpaid_part_leaves_the_hold(self):
        invoice, claim = self.returned_in_full("overpaid")
        self.assertEqual((claim.sats_due, claim.covered_sats), (50000, 50000))
        self.assertEqual((invoice.held, invoice.transaction_id.state), ("pos_closed", "pending"))

    def test_an_overpaid_paid_late_payment_does_not_offer_the_overpaid_amount(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.run_check(16 * 60)
        self.pay(invoice.address, 150000, confirmed=True)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertNotIn("overpaid", [o[0] for o in self.Claim._bsv_options(invoice)])
        self.assertEqual(self.refusal(self.new_claim, invoice, "overpaid"), self.tr(refund_module.OVERPAID_TEXT))

    def test_a_paid_over_payment_without_overpayment_refuses(self):
        invoice = self.over()
        invoice.write({"received_sats": invoice.expected_sats, "settled_sats": invoice.expected_sats})
        self.assertEqual(self.refusal(self.new_claim, invoice, "overpaid"), self.tr(refund_module.OVERPAID_TEXT))

    def test_paid_value_current_rate_and_the_deduction_round_half_to_even(self):
        invoice = self.partial()
        invoice.write({"rate": "10.05", "received_sats": 50000000, "settled_sats": 50000000})
        basis, value = self.Claim._bsv_basis(invoice)
        self.assertEqual((basis, value), (50000000, Decimal("5.02")))
        self.rates["USD"] = "200800000"
        claim = self.new_claim(invoice, "current_rate")
        self.assertEqual(claim.sats_due, 2)
        self.close(claim)
        invoice.write({"received_sats": 5, "settled_sats": 5})
        claim = self.new_claim(invoice, "rate_then", deduction=50)
        self.assertEqual(claim.sats_due, 2)
        self.close(claim)
        invoice.write({"rate": "10.05", "received_sats": 50000000, "settled_sats": 50000000})
        claim = self.new_claim(invoice, "fiat", deduction=50)
        self.assertEqual(claim.fiat_amount, 2.51)

    def test_the_fiat_option_holds_the_value_received_and_fixes_satoshis_at_approval(self):
        invoice = self.partial()
        claim = self.new_claim(invoice, "fiat")
        self.assertEqual((claim.fiat_amount, claim.sats_due), (4.0, 0))
        self.address_in(claim)
        self.rates["USD"] = "8000"
        self.approve(claim)
        self.assertEqual(claim.sats_due, 50000)

    def test_a_custom_amount_in_satoshis_is_fixed_at_creation(self):
        invoice = self.partial()
        claim = self.new_claim(invoice, "custom", custom_amount="0.0001", custom_currency="BSV", deduction=10)
        self.assertEqual((claim.sats_due, claim.custom_amount, claim.custom_currency),
                         (9000, "0.00009000", "BSV"))

    def test_a_custom_amount_in_another_currency_is_fixed_at_approval(self):
        invoice = self.partial()
        self.env.ref("base.EUR").active = True
        self.rates["EUR"] = "5000"
        claim = self.new_claim(invoice, "custom", custom_amount="2.5", custom_currency="EUR")
        self.assertEqual((claim.sats_due, claim.custom_amount, claim.custom_currency),
                         (0, "2.50000000", "EUR"))
        self.address_in(claim)
        self.rates["EUR"] = "6250"
        self.approve(claim)
        self.assertEqual((claim.sats_due, claim.rate), (40000, "6250"))

    def test_custom_amount_refusals(self):
        invoice = self.partial()
        self.env.ref("base.EUR").active = True
        cases = (
            (dict(custom_amount="0", custom_currency="BSV"), self.tr(refund_module.AMOUNT_TEXT)),
            (dict(custom_amount="abc", custom_currency="BSV"), self.tr(refund_module.AMOUNT_TEXT)),
            (dict(custom_amount="-1", custom_currency="USD"), self.tr(refund_module.AMOUNT_TEXT)),
            (dict(custom_amount="1", custom_currency="XYZ"), self.tr(refund_module.CURRENCY_TEXT)),
            (dict(custom_amount="1", custom_currency="EUR"), "Impossible to fetch rate: BSV_EUR"),
            (dict(custom_amount="0.000000001", custom_currency="BSV"), self.tr(refund_module.BSV_DECIMALS_TEXT)),
            (dict(custom_amount="1", custom_currency="BSV", deduction=100), self.tr(refund_module.ZERO_TEXT)),
            (dict(custom_amount="1", custom_currency="BSV", deduction=101), self.tr(refund_module.PERCENT_TEXT)),
        )
        for kwargs, text in cases:
            self.assertEqual(self.refusal(self.new_claim, invoice, "custom", **kwargs), text, kwargs)
        self.assertFalse(invoice.refund_ids)

    def test_options_without_a_settled_payment_are_refused(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.received_sats), ("expired", 0))
        for option in ("rate_then", "current_rate", "fiat"):
            self.assertEqual(self.refusal(self.new_claim, invoice, option), self.tr(refund_module.NO_PAYMENTS_TEXT))
        self.assertFalse(invoice.bsv_can_refund)

    def test_a_dialog_for_a_payment_with_nothing_received_is_refused(self):
        expired = self.make_payment(rate="10000", rate_source="coingecko")
        self.run_check(16 * 60)
        running = self.make_payment(rate="10000", rate_source="coingecko")
        self.assertEqual((expired.status, running.status), ("expired", "new"))
        custom = dict(custom_amount="1", custom_currency="BSV")
        self.assertEqual(self.refusal(self.new_claim, running, "custom", **custom),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        for invoice in (running, expired):
            self.assertEqual(invoice.received_sats, 0)
            dialog = self.env["payment.bsv.refund.dialog"].create(
                dict(invoice_id=invoice.id, option="custom", **custom))
            self.assertEqual(self.refusal(dialog.action_confirm), self.tr(refund_module.NOT_AVAILABLE_TEXT))
            self.assertFalse(invoice.refund_ids)

    def test_the_part_above_the_order_is_returned_after_mark_settled(self):
        late = self.make_payment(rate="10000", rate_source="coingecko")
        self.run_check(16 * 60)
        self.pay(late.address, 150000, confirmed=True)
        self.run_check(60)
        self.assertEqual((late.status, late.exception), ("expired", "paid_late"))
        processing = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(processing.address, 150000)
        self.run_check()
        self.assertEqual((processing.status, processing.exception), ("processing", "paid_over"))
        for invoice in (late, processing):
            invoice.with_user(self.manager)._bsv_decide("settle")
            self.process()
            self.assertEqual((invoice.status, invoice.exception, invoice.transaction_id.state),
                             ("settled", "marked", "done"))
            if invoice is processing:
                # Marked while unconfirmed: nothing is settled to refund until a block settles it.
                self.assertFalse(invoice.bsv_can_refund)
                self.assertEqual(self.refusal(self.new_claim, invoice, "overpaid"),
                                 self.tr(refund_module.OVERPAID_TEXT))
                self.mc.main.mine()
                self.run_check(600)
                self.process()
            self.assertTrue(invoice.bsv_can_refund)
            options = self.Claim._bsv_options(invoice)
            self.assertEqual([(o[0], o[1]) for o in options], [("overpaid", "0.00050000 BSV")])
            claim = self.new_claim(invoice, "overpaid")
            self.assertEqual((claim.sats_due, claim.overpaid_sats), (50000, 50000))
            claim.write({"state": "done", "txid": "ab" * 32})
            self.env.flush_all()
            self.assertFalse(invoice.bsv_can_refund)
            booked = self.Claim._bsv_create_claim(
                invoice, "booked", "rate_then", odoo_amount=10.0, before_amount=10.0)
            self.assertEqual((booked.sats_due, booked.fiat_amount), (100000, 10.0))
            self.assertEqual(claim.sats_due + booked.sats_due, invoice.received_sats)

    def test_a_marked_payment_with_nothing_above_the_order_offers_no_overpaid_part(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.run_check(16 * 60)
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(60)
        invoice.with_user(self.manager)._bsv_decide("settle")
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("settled", "marked"))
        self.assertFalse(invoice.bsv_can_refund)
        self.assertEqual(self.Claim._bsv_options(invoice), [])
        self.assertEqual(self.refusal(self.new_claim, invoice, "overpaid"), self.tr(refund_module.OVERPAID_TEXT))

    def test_the_basis_is_what_was_received_and_never_more_at_a_tolerance(self):
        invoice = self.make_payment(
            expected=100000, threshold=90000, rate="10000", rate_source="coingecko", tolerance=10)
        self.pay(invoice.address, 92000, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual(invoice.status, "settled")
        basis, value = self.Claim._bsv_basis(invoice)
        self.assertEqual((basis, value), (92000, Decimal("9.20")))
        claim = self.new_claim(invoice, "rate_then")
        self.assertEqual(claim.sats_due, 92000)

    def test_a_payment_marked_settled_with_nothing_received_uses_the_expected_amount(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        invoice.with_user(self.manager)._bsv_decide("settle")
        self.assertEqual(invoice.received_sats, 0)
        self.assertEqual(self.Claim._bsv_basis(invoice), (100000, Decimal("10.00")))

    def test_a_payment_marked_settled_before_its_money_settled_has_nothing_to_refund(self):
        invoice = self.make_payment(rate="10000", rate_source="coingecko", speed="1")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.received_sats, invoice.settled_sats),
                         ("processing", 100000, 0))
        invoice.with_user(self.manager)._bsv_decide("settle")
        invoice.invalidate_recordset()
        self.assertEqual((invoice.status, invoice.exception, invoice.settled_sats),
                         ("settled", "marked", 0))
        self.assertEqual(self.Claim._bsv_basis(invoice), (0, Decimal(0)))
        self.assertEqual(self.refusal(self.new_claim, invoice, "rate_then"),
                         self.tr(refund_module.NO_PAYMENTS_TEXT))

    def test_the_dialog_warns_of_a_custom_amount_above_what_was_paid(self):
        invoice = self.partial()
        basis, value = self.Claim._bsv_basis(invoice)
        dialog = self.env["payment.bsv.refund.dialog"].create(
            {"invoice_id": invoice.id, "option": "custom"})
        self.assertEqual((dialog.custom_amount, dialog.overpay_warning), (format(value, "f"), False))
        dialog.custom_amount = format(value + 1, "f")
        self.assertTrue(dialog.overpay_warning)
        dialog.option = "rate_then"
        self.assertFalse(dialog.overpay_warning)
        dialog.write({"option": "custom", "custom_currency": "BSV", "custom_amount": "0.0004"})
        self.assertFalse(dialog.overpay_warning)
        dialog.custom_amount = "0.00040001"
        self.assertTrue(dialog.overpay_warning)
        self.assertEqual(basis, 40000)

    def test_the_refund_dialog_shows_one_refunded_amount_line_and_no_table(self):
        invoice = self.partial()
        dialog = self.env["payment.bsv.refund.dialog"].create({"invoice_id": invoice.id})
        self.assertFalse(dialog.refunded_amount)
        self.assertNotIn("claims", dialog._fields)
        self.Claim.create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "rate_then",
            "sats_due": 10000, "state": "done", "txid": "ab" * 32})
        dialog = self.env["payment.bsv.refund.dialog"].create({"invoice_id": invoice.id})
        self.assertEqual(dialog.refunded_amount, "0.00010000 BSV")
        self.assertTrue(invoice.bsv_can_refund)
        arch = self.env["payment.bsv.refund.dialog"].get_view(view_type="form")["arch"]
        self.assertNotIn("Apply an optional deduction", arch)
        self.assertNotIn("No refund is done.", arch)

    def test_a_new_claim_asks_only_for_what_is_left_after_a_done_claim(self):
        invoice = self.partial()
        self.Claim.create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "custom",
            "custom_amount": "0.0001", "custom_currency": "BSV",
            "sats_due": 10000, "state": "done", "txid": "ab" * 32})
        self.assertEqual(self.Claim._bsv_basis(invoice), (30000, Decimal("3.00")))
        options = {key: label for key, label, _text in self.Claim._bsv_options(invoice)}
        self.assertEqual(options["rate_then"], "0.00030000 BSV")
        self.assertEqual(options["fiat"], "3.00 %s" % invoice.currency_id.name)
        self.assertEqual(self.new_claim(invoice, "rate_then").sats_due, 30000)

    def test_a_booked_claim_after_a_done_claim_asks_only_for_what_is_left(self):
        invoice = self.settled()
        self.Claim.create({
            "invoice_id": invoice.id, "kind": "booked", "option": "rate_then",
            "sats_due": 50000, "state": "done", "txid": "ab" * 32})
        claim = self.Claim._bsv_create_claim(
            invoice, "booked", "rate_then", odoo_amount=5.0, before_amount=5.0)
        self.assertEqual((claim.sats_due, claim.fiat_amount), (50000, 5.0))

    def test_buttons_are_hidden_when_done_claims_cover_the_amount_received(self):
        invoice = self.partial()
        self.assertTrue(invoice.bsv_can_refund and invoice.bsv_can_settle)
        self.Claim.create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "rate_then",
            "sats_due": 40000, "state": "done", "txid": "ab" * 32})
        self.assertEqual(invoice.refunded_sats, 40000)
        self.assertFalse(invoice.bsv_can_refund)
        # Mark settled shows by status only.
        self.assertTrue(invoice.bsv_can_settle)
        self.assertEqual(self.refusal(invoice.with_user(self.manager).action_bsv_refund),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))


@tagged("post_install", "-at_install", "payment_bsv")
class TestClaimLifecycle(RefundCase):

    def claim_at(self, state="waiting_address", option=None, address=CUSTOMER_ADDRESS):
        """A claim in a state. One in `address_received` waits for Approve, so it is `fiat`."""
        invoice = self.partial()
        claim = self.new_claim(invoice, option or ("fiat" if state == "address_received" else "rate_then"))
        if state in ("address_received", "approved"):
            self.address_in(claim, address)
        if state == "approved":
            self.approve(claim)
        return claim

    def test_the_claim_page_token_and_link(self):
        claim = self.claim_at()
        self.assertEqual(
            claim.access_token, payment_utils.generate_access_token(claim.name, claim.id, env=self.env))
        self.assertIn("/payment/bsv/refund/%s?access_token=%s" % (claim.id, claim.access_token), claim.claim_url)
        other = self.claim_at()
        self.assertNotEqual(other.access_token, claim.access_token)
        self.assertFalse(hasattr(claim, "action_email_link"))

    def test_address_validation(self):
        claim = self.claim_at(option="fiat")
        for bad in ("", "abc", OTHER_ADDRESS[:-1] + "x", "mqkhEMH6NCeYjFybv7pvFC22MFeaNT9AQC"):
            self.assertEqual(self.refusal(claim._bsv_submit_address, bad), "A valid address was not provided")
        self.assertEqual(self.tr(refund_module.CLAIM_BAD_ADDRESS), "A valid address was not provided")
        self.assertEqual(claim.state, "waiting_address")
        claim._bsv_submit_address("  %s " % CUSTOMER_ADDRESS)
        self.assertEqual((claim.state, claim.refund_address), ("address_received", CUSTOMER_ADDRESS))
        self.assertEqual(self.refusal(claim._bsv_submit_address, OTHER_ADDRESS),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.assertEqual(claim.refund_address, CUSTOMER_ADDRESS)

    def test_the_address_leaves_no_note_and_no_to_do(self):
        claim = self.claim_at()
        self.address_in(claim)
        self.assertFalse([text for _tx_id, text in self.notes if "refund address" in text.lower()])
        self.assertFalse(hasattr(refund_module, "ADDRESS_ALERT_TEXT"))

    def test_any_valid_address_is_accepted_even_a_shop_address(self):
        claim = self.claim_at()
        claim._bsv_submit_address(claim.invoice_id.address)
        self.assertEqual((claim.state, claim.refund_address), ("approved", claim.invoice_id.address))

    def test_an_address_of_another_network_is_refused(self):
        claim = self.claim_at()
        test_address = receive_addresses(TPUB0)[3]
        self.assertEqual(self.refusal(claim._bsv_submit_address, test_address),
                         self.tr(refund_module.CLAIM_TEXTS["claim_bad_address"]))

    def test_the_refund_addresses_are_read_together(self):
        claims = [self.claim_at("approved", address=address)
                  for address in (CUSTOMER_ADDRESS, OTHER_ADDRESS)]
        before = self.mc.count("bsva", "addresses/history")
        self.Claim._bsv_check_open()
        self.assertEqual(self.mc.count("bsva", "addresses/history") - before, 1)
        tx = self.pay(claims[1].refund_address, 40000)
        self.Claim._bsv_check_open()
        self.env.invalidate_all()
        self.assertEqual(self.mc.count("bsva", "addresses/history") - before, 2)
        self.assertEqual([claim.txid for claim in claims], [False, tx.txid])

    def test_only_the_claims_of_the_given_networks_are_checked(self):
        claim = self.claim_at("approved", address=CUSTOMER_ADDRESS)
        network = claim.invoice_id.network
        other = "test" if network == "main" else "main"
        before = len(self.mc.calls)
        self.Claim._bsv_check_open([other])
        self.assertEqual(len(self.mc.calls), before)
        self.Claim._bsv_check_open([network])
        self.assertGreater(len(self.mc.calls), before)

    def test_sent_becomes_done_only_after_one_confirmation(self):
        claim = self.claim_at("approved")
        self.assertEqual(claim.sats_due, 40000)
        self.send(claim)
        self.assertEqual(claim.state, "sent")
        self.run_check()
        self.assertEqual(claim.state, "sent")
        self.assertFalse(claim.paid_output_ids)
        self.mc.main.mine()
        self.run_check()
        self.assertEqual(claim.state, "done")
        self.assertTrue(claim.done_at)
        self.assertEqual(claim.paid_output_ids.mapped("sats"), [40000.0])
        self.assertEqual(claim.invoice_id.refunded_sats, 40000)

    def test_the_check_finds_the_payment_by_itself_and_an_outside_wallet_waits_for_the_merchant(self):
        claim = self.claim_at("approved")
        self.assertFalse(claim.txid)
        tx = self.pay(claim.refund_address, 40000)
        self.run_check()
        self.process()
        self.assertEqual((claim.state, claim.txid), ("approved", tx.txid))
        self.assertEqual(self.tr(refund_module.EXTERNAL_TEXT),
                         "A payment that was made to an approved payout by an external wallet is waiting for your confirmation.")
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual(claim.state, "sent")
        self.assertEqual(self.refusal(claim.with_user(self.manager).action_mark_paid),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))

    def test_an_outside_wallet_payment_on_a_refund_transaction_shows_the_waiting_text(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        self.address_in(claim)
        self.approve(claim)
        self.pay(claim.refund_address, int(claim.sats_due))
        self.run_check()
        self.process()
        self.assertEqual((claim.state, bool(claim.txid)), ("approved", True))
        self.assertEqual(claim.transaction_id.state_message, self.message(refund_module.EXTERNAL_TEXT))
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual(claim.transaction_id.state_message,
                         self.message("In Progress"))

    def test_a_payment_that_spends_the_coins_the_module_recorded_moves_on_by_itself(self):
        claim = self.claim_at("approved")
        tx = self.send(claim, internal=True)
        self.assertEqual((claim.state, claim.txid), ("sent", tx.txid))
        self.mc.main.mine()
        self.run_check()
        self.assertEqual(claim.state, "done")

    def test_the_change_of_a_refund_back_to_the_payment_address_is_never_received(self):
        claim = self.claim_at("approved")
        invoice = claim.invoice_id
        received = invoice.received_sats
        output = invoice.output_ids[:1]
        # The merchant's wallet sends its change back to the address it spends from.
        tx = make_tx([(claim.refund_address, int(claim.sats_due)), (invoice.address, 5000)],
                     parent=(output.txid, output.vout))
        self.mc.main.add_to_mempool(tx)
        # The payment is checked in the run before the refund check stores the refund.
        invoice.next_check_at = self.clock
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("sent", tx.txid))
        self.assertEqual(invoice.received_sats, received)
        self.assertNotIn(tx.txid, invoice.output_ids.mapped("txid"))
        self.mc.main.mine()
        self.run_check(11 * 60)
        self.assertEqual(claim.state, "done")
        self.assertEqual(invoice.received_sats, received)
        self.assertNotIn(tx.txid, invoice.output_ids.mapped("txid"))

    def test_the_change_of_a_refund_completed_before_the_check_saw_it_is_never_received(self):
        claim = self.claim_at("approved")
        invoice = claim.invoice_id
        received = invoice.received_sats
        output = invoice.output_ids[:1]
        # The wallet takes the fee from the amount, so the refund check never finds this payment.
        tx = make_tx([(claim.refund_address, int(claim.sats_due) - 200), (invoice.address, 5000)],
                     parent=(output.txid, output.vout))
        self.mc.main.add_to_mempool(tx)
        # "Mark as already paid" before any check saw the payment completes the refund at once.
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual((claim.state, claim.txid), ("done", False))
        invoice.next_check_at = self.clock
        self.run_check()
        self.assertEqual(invoice.received_sats, received)
        self.assertNotIn(tx.txid, invoice.output_ids.mapped("txid"))
        # It is kept with the transactions that are no payment, so it is not read again.
        self.assertIn(tx.txid, invoice.other_txids.split())

    def test_a_refund_that_spends_another_payment_adds_nothing_to_that_payment(self):
        claim = self.claim_at("approved")
        other = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(other.address, 40000, confirmed=True)
        self.run_check()
        self.assertEqual(other.received_sats, 40000)
        output = other.output_ids[:1]
        # The wallet spends the other payment and sends its change back to that address.
        tx = make_tx([(claim.refund_address, int(claim.sats_due)), (other.address, 70000)],
                     parent=(output.txid, output.vout))
        self.mc.main.add_to_mempool(tx)
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual(claim.state, "done")
        other.next_check_at = self.clock
        self.run_check()
        self.assertEqual(other.received_sats, 40000)
        self.assertNotEqual(other.status, "processing")
        self.assertNotIn(tx.txid, other.output_ids.mapped("txid"))
        self.assertIn(tx.txid, other.other_txids.split())

    def refund_twice(self, mark_second_paid=False):
        """Two refunds: the second spends only the change the first sent back to the payment
        address. Returns the payment, its Received before the refunds and the second refund."""
        first = self.claim_at("approved")
        invoice = first.invoice_id
        received = invoice.received_sats
        output = invoice.output_ids[:1]
        # The merchant's wallet sends its change back to the address it spends from.
        one = make_tx([(first.refund_address, int(first.sats_due)), (invoice.address, 50000)],
                      parent=(output.txid, output.vout))
        self.mc.main.add_to_mempool(one)
        invoice.next_check_at = self.clock
        self.run_check()
        self.assertEqual(invoice.received_sats, received)
        self.assertEqual((first.state, first.txid), ("sent", one.txid))
        second = self.claim_at("approved", address=OTHER_ADDRESS)
        # The module never recorded that change.
        two = make_tx([(second.refund_address, int(second.sats_due)), (invoice.address, 9000)],
                      parent=(one.txid, 1))
        self.mc.main.add_to_mempool(two)
        if mark_second_paid:
            second.with_user(self.manager).action_mark_paid()
            self.assertEqual((second.state, second.txid), ("done", False))
        # The payment is checked in the run before the refund check stores the second refund.
        invoice.next_check_at = self.clock
        self.run_check()
        return invoice, received, two

    def test_a_refund_that_spends_the_change_of_an_earlier_refund_adds_nothing(self):
        invoice, received, two = self.refund_twice()
        self.assertEqual(invoice.received_sats, received)
        self.assertNotIn(two.txid, invoice.output_ids.mapped("txid"))
        self.assertIn(two.txid, invoice.other_txids.split())

    def test_the_change_of_a_second_refund_marked_paid_before_the_check_is_never_received(self):
        invoice, received, two = self.refund_twice(mark_second_paid=True)
        self.assertEqual(invoice.received_sats, received)
        self.assertNotIn(two.txid, invoice.output_ids.mapped("txid"))
        self.assertIn(two.txid, invoice.other_txids.split())

    def test_a_commit_on_a_claim_before_its_lock_does_not_stop_the_other_claims(self):
        claims = [self.claim_at("approved", address=address)
                  for address in (CUSTOMER_ADDRESS, OTHER_ADDRESS)]
        tx = self.pay(claims[0].refund_address, 40000)
        claim_class = type(self.Claim)
        original = claim_class.try_lock_for_update
        failed = []

        def lock(records, *args, **kwargs):
            # A merchant action on the newer claim, which is checked first, committed after the
            # snapshot started.
            if records == claims[1] and not failed:
                failed.append(records.id)
                raise psycopg2.errors.SerializationFailure()
            return original(records, *args, **kwargs)

        with patch.object(claim_class, "try_lock_for_update", lock), \
                patch.object(type(self.env["ir.cron"]), "_rollback_progress") as rollback:
            self.Claim._bsv_check_open()
        self.env.invalidate_all()
        self.assertEqual(failed, [claims[1].id])
        rollback.assert_called_once()
        self.assertEqual([claim.txid for claim in claims], [tx.txid, False])

    def test_a_claim_cancelled_while_the_check_asks_the_services_stays_cancelled(self):
        """The merchant cancels the claim after the check chose it and before the check locks it."""
        claim = self.claim_at("approved")
        self.pay(claim.refund_address, 40000)
        claim_class = type(self.Claim)
        original = claim_class._bsv_read_history

        def slow_answers(records, claims):
            answers = original(records, claims)
            self.assertEqual(claims.mapped("state"), ["approved"])
            self.env.cr.execute(
                "UPDATE payment_bsv_refund SET state = 'cancelled' WHERE id = %s", (claim.id,))
            return answers

        with patch.object(claim_class, "_bsv_read_history", slow_answers):
            self.Claim._bsv_check_open()
        self.env.invalidate_all()
        self.assertEqual((claim.state, claim.txid), ("cancelled", False))

    def test_nothing_found_leaves_the_claim_awaiting_payment(self):
        claim = self.claim_at("approved")
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", False))
        self.assertFalse(claim.external_text)
        self.assertFalse(hasattr(claim, "action_check_payment"))
        self.assertNotIn("check_note", claim._fields)

    def test_a_transaction_listed_by_one_family_only_is_not_found(self):
        claim = self.claim_at("approved")
        self.pay(claim.refund_address, 40000, confirmed=True)
        self.mc.fail("bananablocks", "500")
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", False))

    def test_only_the_exact_amount_is_found(self):
        claim = self.claim_at("approved")
        for sats in (39999, 40001):
            self.pay(claim.refund_address, sats, confirmed=True)
            self.run_check()
            self.assertEqual((claim.state, claim.txid), ("approved", False), sats)

    def test_outputs_to_the_address_that_add_up_to_the_amount_are_found(self):
        claim = self.claim_at("approved")
        parent = make_tx([(b"Q", 100000)])
        self.mc.main.known[parent.txid] = parent
        tx = make_tx([(claim.refund_address, 15000), (claim.refund_address, 25000)],
                     parent=(parent.txid, 0))
        self.mc.main.add_to_mempool(tx)
        self.mc.main.mine()
        self.run_check()
        self.assertEqual(claim.txid, tx.txid)
        claim.with_user(self.manager).action_mark_paid()
        self.run_check()
        self.assertEqual(claim.state, "done")
        self.assertEqual(sorted(claim.paid_output_ids.mapped("vout")), [0, 1])

    def test_one_output_of_the_amount_is_not_enough_when_the_outputs_add_up_to_more(self):
        claim = self.claim_at("approved")
        parent = make_tx([(b"Q", 100000)])
        self.mc.main.known[parent.txid] = parent
        tx = make_tx([(claim.refund_address, 40000), (claim.refund_address, 10000)],
                     parent=(parent.txid, 0))
        self.mc.main.add_to_mempool(tx)
        self.mc.main.mine()
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", False))

    def test_a_transaction_mined_before_the_approval_never_completes_the_claim(self):
        claim = self.claim_at("address_received")
        self.pay(claim.refund_address, 40000, confirmed=True)
        self.run_check()
        self.approve(claim)
        self.run_check()
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", False))
        self.assertFalse(claim.paid_output_ids)

    def test_a_transaction_that_completed_another_claim_is_not_matched_again(self):
        first = self.claim_at("approved")
        self.send(first, confirmed=True)
        self.assertEqual(first.state, "done")
        second = self.new_claim(self.partial())
        self.address_in(second)
        self.approve(second)
        self.run_check()
        self.run_check()
        self.assertEqual((second.state, second.txid), ("approved", False))

    def test_one_transaction_can_complete_two_claims_through_different_outputs(self):
        first = self.claim_at("approved")
        second_payment = self.partial()
        second = self.new_claim(second_payment)
        self.address_in(second, OTHER_ADDRESS)
        self.approve(second)
        parent = make_tx([(b"Q", 100000)])
        self.mc.main.known[parent.txid] = parent
        tx = make_tx([(first.refund_address, 40000), (second.refund_address, 40000)],
                     parent=(parent.txid, 0))
        self.mc.main.add_to_mempool(tx)
        self.mc.main.mine()
        self.run_check()
        self.assertEqual((first.txid, second.txid), (tx.txid, tx.txid))
        first.with_user(self.manager).action_mark_paid()
        second.with_user(self.manager).action_mark_paid()
        self.run_check()
        self.assertEqual((first.state, second.state), ("done", "done"))
        self.assertEqual(sorted(self.env["payment.bsv.refund.output"].search(
            [("txid", "=", tx.txid)]).mapped("vout")), [0, 1])

    def test_each_claim_takes_the_output_that_fits_it(self):
        small = self.new_claim(self.partial(30000))
        big = self.new_claim(self.partial(70000))
        for claim, address in ((small, CUSTOMER_ADDRESS), (big, OTHER_ADDRESS)):
            self.address_in(claim, address)
            self.approve(claim)
        self.assertEqual((small.sats_due, big.sats_due), (30000, 70000))
        parent = make_tx([(b"Q", 100000)])
        self.mc.main.known[parent.txid] = parent
        tx = make_tx([(big.refund_address, 70000), (small.refund_address, 30000)],
                     parent=(parent.txid, 0))
        self.mc.main.add_to_mempool(tx)
        self.mc.main.mine()
        self.run_check()
        small.with_user(self.manager).action_mark_paid()
        big.with_user(self.manager).action_mark_paid()
        self.run_check()
        self.assertEqual((small.state, big.state), ("done", "done"))
        self.assertEqual(small.paid_output_ids.mapped("vout"), [1])
        self.assertEqual(big.paid_output_ids.mapped("vout"), [0])

    def test_an_unbooked_claim_in_bsv_is_approved_by_the_address(self):
        self.assertTrue(self.chain_row("main").agreed_height)
        cases = [
            (self.partial(), "rate_then", {}, 40000),
            (self.partial(), "current_rate", {}, 40000),
            (self.over(), "overpaid", {}, 50000),
            (self.partial(), "custom", dict(custom_amount="0.0001", custom_currency="BSV"), 10000),
        ]
        for invoice, option, extra, sats in cases:
            claim = self.new_claim(invoice, option, **extra)
            self.assertEqual(claim.sats_due, sats, option)
            claim._bsv_submit_address(invoice.address)
            height = self.chain_row("main").agreed_height
            self.assertEqual(
                (claim.state, claim.approved_height, claim.sats_due), ("approved", height, sats), option)

    def test_fiat_and_other_currencies_wait_for_approve(self):
        self.env.ref("base.EUR").active = True
        self.rates["EUR"] = "5000"
        for option, extra in (("fiat", {}), ("custom", dict(custom_amount="2", custom_currency="EUR"))):
            invoice = self.partial()
            claim = self.new_claim(invoice, option, **extra)
            claim._bsv_submit_address(invoice.address)
            self.assertEqual(claim.state, "address_received", option)

    def test_a_booked_claim_always_waits_for_approve(self):
        invoice = self.settled()
        for option in ("fiat", "rate_then", "current_rate"):
            self.provider.bsv_refund_variant = option
            self.refund_wizard(invoice, self.manager).action_refund()
            claim = invoice.refund_ids.filtered(lambda c: c.state == "waiting_address")
            self.assertEqual((claim.kind, claim.option), ("booked", option))
            claim._bsv_submit_address(CUSTOMER_ADDRESS)
            self.assertEqual(claim.state, "address_received", option)
            claim.with_user(self.manager).action_cancel_claim()

    def test_without_a_chain_height_the_claim_waits_for_approve(self):
        claim = self.claim_at()
        self.chain_row("main").agreed_height = 0
        claim._bsv_submit_address(CUSTOMER_ADDRESS)
        self.assertEqual(claim.state, "address_received")

    def test_an_auto_approved_claim_is_completed_by_the_check(self):
        claim = self.claim_at("approved")
        tx = self.send(claim, confirmed=True)
        self.assertEqual((claim.state, claim.txid), ("done", tx.txid))
        self.assertEqual(claim.paid_output_ids.mapped("sats"), [40000])

    def test_a_dropped_on_time_output_mined_after_a_refund_leaves_the_payment_expired_and_paid_late(self):
        # Part paid and confirmed, the rest refused by the Broadcaster, the payment expires, the
        # part is refunded, then the dropped output is mined.
        # An Expired payment never moves to Processing or Settled by itself.
        invoice = self.make_payment(rate="10000", rate_source="coingecko")
        self.pay(invoice.address, 40000, confirmed=True)
        self.pay(invoice.address, 60000)
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 465}')
        self.run_check()
        self.run_check(16 * 60)
        self.process()
        self.assertEqual((invoice.status, invoice.exception, invoice.received_sats),
                         ("expired", "paid_partial", 40000))
        claim = self.new_claim(invoice)
        self.address_in(claim)
        self.send(claim, confirmed=True)
        self.assertEqual(claim.state, "done")
        self.mc.main.mine()
        self.run_check(60)
        self.run_check(60)
        self.process()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "paid_late", "cancel"))
        self.assertEqual(invoice.transaction_id.state, "cancel")
        self.assertFalse(invoice.transaction_id.payment_id)

    def test_a_transaction_mined_before_the_address_never_completes_an_auto_approved_claim(self):
        claim = self.new_claim(self.partial())
        self.pay(CUSTOMER_ADDRESS, 40000, confirmed=True)
        self.run_check()
        self.address_in(claim)
        self.assertEqual(claim.state, "approved")
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", False))

    def test_a_refund_transaction_is_never_counted_as_a_payment(self):
        claim = self.claim_at("approved")
        self.send(claim, confirmed=True)
        self.assertEqual(claim.state, "done")
        self.assertFalse(self.env["payment.bsv.output"].search([("txid", "=", claim.txid)]))

    def test_cancel_works_in_every_open_state(self):
        for state in ("waiting_address", "address_received", "approved"):
            claim = self.claim_at(state, "fiat")
            claim.with_user(self.manager).action_cancel_claim()
            self.assertEqual(claim.state, "cancelled")
            self.assertFalse(claim.invoice_id.refund_ids.filtered(lambda c: c.state in refund_module.OPEN_STATES))
            self.assertTrue(claim.invoice_id.bsv_can_refund)
            self.assertEqual(self.refusal(claim.with_user(self.manager).action_cancel_claim),
                             self.tr(refund_module.NOT_AVAILABLE_TEXT))

    def test_an_in_progress_claim_cannot_be_cancelled(self):
        claim = self.claim_at("approved")
        self.send(claim, internal=True)
        self.assertEqual(claim.state, "sent")
        self.assertEqual(self.refusal(claim.with_user(self.manager).action_cancel_claim),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.assertEqual(claim.state, "sent")
        self.assertIn(claim, claim.invoice_id.refund_ids.filtered(lambda c: c.state in refund_module.OPEN_STATES))
        # A claim that Mark as already paid moved to In Progress is held the same way.
        other = self.claim_at("approved", address=OTHER_ADDRESS)
        self.send(other)
        self.assertEqual(other.state, "sent")
        self.assertEqual(self.refusal(other.with_user(self.manager).action_cancel_claim),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.assertEqual(other.state, "sent")
        self.assertEqual(self.refusal(self.Claim._bsv_create_claim, other.invoice_id, "unbooked", "rate_then"),
                         "Refund in process")

    def test_mark_as_already_paid_with_a_found_payment_moves_to_in_progress(self):
        claim = self.claim_at("approved")
        tx = self.send(claim, mark=False)
        self.assertEqual((claim.state, claim.txid), ("approved", tx.txid))
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual((claim.state, claim.done_at), ("sent", False))

    def test_mark_as_already_paid_without_a_found_payment_completes_the_refund(self):
        claim = self.claim_at("approved")
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", False))
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual((claim.state, claim.txid), ("done", False))
        self.assertTrue(claim.done_at)
        self.assertEqual(claim.invoice_id.refunded_sats, 40000)
        self.assertEqual(self.refusal(claim.with_user(self.manager).action_mark_paid),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))

    def test_mark_as_already_paid_without_a_found_payment_completes_the_refund_transaction(self):
        invoice = self.settled()
        self.refund_wizard(invoice).action_refund()
        claim = invoice.refund_ids
        self.address_in(claim)
        self.approve(claim)
        claim.with_user(self.manager).action_mark_paid()
        self.process()
        self.assertEqual(claim.state, "done")
        self.assertEqual(claim.transaction_id.state, "done")
        self.assertEqual(claim.transaction_id.state_message,
                         self.message("Completed"))

    def test_the_waiting_text_is_on_the_claim_itself_even_with_no_odoo_transaction(self):
        claim = self.claim_at("approved")
        self.assertFalse(claim.transaction_id)
        self.assertFalse(claim.external_text)
        self.send(claim, mark=False)
        self.assertTrue(claim.txid)
        self.assertEqual(
            claim.external_text,
            "A payment that was made to an approved payout by an external wallet is waiting "
            "for your confirmation.")
        claim.with_user(self.manager).action_mark_paid()
        self.assertFalse(claim.external_text)

    def test_the_mark_button_shows_on_every_awaiting_payment_claim_and_cancel_only_before_progress(self):
        arch = self.env["payment.bsv.refund"].get_view(
            self.env.ref("payment_bsv.payment_bsv_refund_view_form").id)["arch"].replace("'", "&#39;")
        self.assertIn('invisible="state != &#39;approved&#39;"', arch)
        self.assertIn("state not in (&#39;waiting_address&#39;, &#39;address_received&#39;, &#39;approved&#39;)", arch)

    def test_an_in_progress_claim_whose_transaction_vanished_is_marked_awaiting_payment_and_completes(self):
        claim = self.claim_at("approved")
        tx = self.send(claim, internal=True)
        self.assertEqual((claim.state, claim.txid), ("sent", tx.txid))
        # The wallet rebuilt the transaction: the first one is gone for good.
        self.mc.main.mempool.remove(tx.txid)
        self.run_check()
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("sent", tx.txid), "no automatic revert")
        self.assertEqual(self.refusal(claim.with_user(self.manager).action_cancel_claim),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        action = claim.with_user(self.manager).action_mark_awaiting_payment()
        self.assertEqual(action["params"]["message"], "Payout payments have been marked as awaiting payment")
        self.assertEqual((claim.state, claim.txid, claim.checked_at), ("approved", False, False))
        self.process()
        self.assertEqual(self.refusal(claim.with_user(self.manager).action_mark_awaiting_payment),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))
        # The replacement is found, and one confirmation completes the refund.
        self.send(claim, internal=True, confirmed=True)
        self.run_check()
        self.assertEqual(claim.state, "done")
        self.assertEqual(claim.paid_output_ids.mapped("sats"), [40000.0])

    def test_mark_as_awaiting_payment_is_refused_outside_in_progress(self):
        claim = self.claim_at("approved")
        manager = claim.with_user(self.manager)
        refused = self.tr(refund_module.NOT_AVAILABLE_TEXT)
        self.assertEqual(self.refusal(manager.action_mark_awaiting_payment), refused)
        self.send(claim, confirmed=True)
        self.assertEqual(claim.state, "done")
        self.assertEqual(self.refusal(manager.action_mark_awaiting_payment), refused)
        waiting = self.claim_at("address_received", address=OTHER_ADDRESS)
        self.assertEqual(self.refusal(waiting.with_user(self.manager).action_mark_awaiting_payment), refused)
        arch = self.env["payment.bsv.refund"].get_view(
            self.env.ref("payment_bsv.payment_bsv_refund_view_form").id)["arch"].replace("'", "&#39;")
        self.assertRegex(arch, r'name="action_mark_awaiting_payment"[^>]*invisible="state != &#39;sent&#39;"')

    def test_an_outside_candidate_that_vanished_is_replaced_by_a_new_matching_payment(self):
        claim = self.claim_at("approved")
        first = self.pay(claim.refund_address, 40000)
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", first.txid))
        self.mc.main.mempool.remove(first.txid)
        second = self.pay(claim.refund_address, 40000)
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", second.txid))
        claim.with_user(self.manager).action_mark_paid()
        self.assertEqual(claim.state, "sent")

    def test_a_stored_outside_candidate_that_is_still_listed_is_kept(self):
        claim = self.claim_at("approved")
        first = self.pay(claim.refund_address, 40000)
        self.run_check()
        self.pay(claim.refund_address, 40000)
        self.run_check()
        self.assertEqual((claim.state, claim.txid), ("approved", first.txid))

    def test_after_disconnect_refunds_still_get_the_current_rate_from_the_payment_key(self):
        invoice = self.settled()
        partial = self.partial()
        self.env.ref("base.EUR").active = True
        self.rates["EUR"] = "5000"
        fiat = self.new_claim(partial, "fiat")
        self.address_in(fiat)
        self.provider.action_bsv_disconnect()
        self.assertFalse(self.provider.bsv_key_id)
        # Approve fixes the amount at the current rate.
        self.approve(fiat)
        self.assertTrue(fiat.sats_due)
        self.assertEqual(fiat.rate, "10000")
        # A custom amount in another currency, made after Disconnect.
        self.close(fiat)
        custom = self.new_claim(partial, "custom", custom_amount="2.5", custom_currency="EUR")
        self.address_in(custom)
        self.approve(custom)
        self.assertEqual((custom.sats_due, custom.rate), (50000, "5000"))
        # The refund dialog still offers the current rate.
        self.assertIn("current_rate", [row[0] for row in self.Claim._bsv_options(partial)])
        # Odoo's Refund with the variant "current rate" is created.
        self.provider.bsv_refund_variant = "current_rate"
        self.refund_wizard(invoice).action_refund()
        self.assertEqual(invoice.refund_ids.option, "current_rate")
        self.assertEqual(invoice.refund_ids.rate, "10000")

    def test_an_address_another_open_claim_uses_is_refused(self):
        first = self.claim_at("waiting_address", "fiat")
        second = self.claim_at("waiting_address", "fiat")
        first._bsv_submit_address(CUSTOMER_ADDRESS)
        self.assertEqual(self.refusal(second._bsv_submit_address, CUSTOMER_ADDRESS),
                         "This address is already used for another payout")
        self.assertEqual((second.state, second.refund_address), ("waiting_address", False))
        second._bsv_submit_address(OTHER_ADDRESS)
        self.assertEqual(second.state, "address_received")

    def test_the_address_is_free_again_once_the_first_claim_is_done_or_cancelled(self):
        first = self.claim_at("waiting_address", "fiat")
        first._bsv_submit_address(CUSTOMER_ADDRESS)
        first.with_user(self.manager).action_cancel_claim()
        second = self.claim_at("waiting_address", "fiat")
        second._bsv_submit_address(CUSTOMER_ADDRESS)
        self.assertEqual(second.state, "address_received")
        second.state = "done"
        self.env.flush_all()
        third = self.claim_at("waiting_address", "fiat")
        third._bsv_submit_address(CUSTOMER_ADDRESS)
        self.assertEqual(third.state, "address_received")

    def test_a_done_claim_cannot_be_cancelled(self):
        claim = self.claim_at("approved")
        self.send(claim, confirmed=True)
        self.assertEqual(self.refusal(claim.with_user(self.manager).action_cancel_claim),
                         self.tr(refund_module.NOT_AVAILABLE_TEXT))

    def test_the_steps_follow_the_states(self):
        claim = self.claim_at(option="fiat")
        manager = claim.with_user(self.manager)
        self.assertEqual(self.refusal(manager.action_approve), self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.assertEqual(self.refusal(manager.action_mark_paid), self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.address_in(claim)
        self.assertEqual(self.refusal(manager.action_mark_paid), self.tr(refund_module.NOT_AVAILABLE_TEXT))
        self.approve(claim)
        self.assertEqual(self.refusal(manager.action_approve), self.tr(refund_module.NOT_AVAILABLE_TEXT))

    def test_billing_users_refund_and_decide_with_no_manager_text(self):
        claim = self.claim_at("address_received")
        as_biller = claim.with_user(self.biller)
        as_biller.action_approve()
        self.assertEqual(claim.state, "approved")
        as_biller.action_cancel_claim()
        self.assertEqual(claim.state, "cancelled")
        invoice = self.partial().with_user(self.biller)
        action = invoice.action_bsv_refund()
        self.assertEqual(action["res_model"], "payment.bsv.refund.dialog")
        outsider = new_test_user(self.env, login="bsv_outsider", groups="base.group_user")
        for method in ("action_approve", "action_mark_paid", "action_cancel_claim"):
            with self.assertRaises(AccessError) as caught:
                getattr(claim.with_user(outsider), method)()
            self.assertNotIn("accounting manager", str(caught.exception))
        with self.assertRaises(AccessError):
            self.partial().with_user(outsider).action_bsv_refund()

    def test_a_claim_in_the_form_shows_the_amount_but_no_send_box(self):
        claim = self.claim_at("approved")
        self.assertEqual(claim.amount_text, "0.00040000 BSV")
        self.assertNotIn("send_text", claim._fields)
        self.assertNotIn("send_qr", claim._fields)


@tagged("post_install", "-at_install", "payment_bsv")
class TestCoverage(RefundCase):
    """What a refund covers of the satoshis received decides what is left to refund."""

    def finish(self, claim):
        self.address_in(claim)
        self.approve(claim)
        self.send(claim, confirmed=True)
        self.process()
        self.assertEqual(claim.state, "done")

    def returned_in_full(self, option, **kwargs):
        invoice = self.over(held=True)
        claim = self.new_claim(invoice, option, **kwargs)
        self.finish(claim)
        return invoice, claim

    def booked_refund(self, invoice, option="rate_then", amount=None):
        self.provider.bsv_refund_variant = option
        self.refund_wizard(invoice, self.manager, amount=amount).action_refund()
        self.env.invalidate_all()
        return invoice.refund_ids.filtered(lambda c: c.state == "waiting_address")

    def over_at(self, rate, sats, expected):
        self.rates["USD"] = rate
        invoice = self.make_payment(rate=rate, rate_source="coingecko", expected=expected)
        self.pay(invoice.address, sats, confirmed=True)
        with patch.object(type(invoice), "_bsv_pos_closed", lambda record: True):
            self.run_check()
        self.process()
        self.assertEqual((invoice.status, invoice.held), ("settled", "pos_closed"))
        return invoice

    def test_a_booked_partial_refund_leaves_the_rest_to_refund(self):
        invoice = self.settled()
        first = self.booked_refund(invoice, amount=9.0)
        self.assertEqual((first.option, first.sats_due, first.covered_sats, first.transaction_id.amount),
                         ("custom", 0, 90000, -9.0))
        self.finish(first)
        self.assertEqual(invoice.refunded_sats, 90000)
        self.assertEqual(self.Claim._bsv_basis(invoice), (10000, Decimal("1.00")))
        wizard = self.refund_wizard(invoice, self.manager)
        self.assertEqual(wizard.amount_to_refund, 1.0)
        wizard.action_refund()
        self.env.invalidate_all()
        second = invoice.refund_ids - first
        self.assertEqual((second.state, second.sats_due, second.covered_sats, second.transaction_id.amount),
                         ("waiting_address", 10000, 10000, -1.0))
        self.finish(second)
        self.assertEqual(invoice.refunded_sats, invoice.received_sats)

    def test_a_booked_partial_refund_then_the_rest_matches_odoo(self):
        invoice = self.settled()
        first = self.booked_refund(invoice, amount=4.5)
        self.assertEqual((first.option, first.custom_amount, first.covered_sats), ("custom", "4.50", 45000))
        self.finish(first)
        wizard = self.refund_wizard(invoice, self.manager)
        self.assertEqual(wizard.amount_to_refund, 5.5)
        second = self.booked_refund(invoice, option="fiat")
        self.assertEqual((second.fiat_amount, second.transaction_id.amount), (5.5, -5.5))
        self.finish(second)
        payments = (first | second).transaction_id.payment_id
        self.assertEqual(sorted(payments.mapped("amount")), [4.5, 5.5])
        self.assertEqual(sum((first | second).mapped("sats_due")), 100000)

    def test_a_booked_refund_of_a_payment_within_the_tolerance_leaves_what_odoo_still_offers(self):
        invoice = self.settled(sats=92000, expected=100000, threshold=90000, tolerance=10)
        first = self.booked_refund(invoice, amount=9.5)
        self.assertEqual((first.transaction_id.amount, first.covered_sats), (-9.5, 92000))
        self.finish(first)
        self.assertEqual(self.Claim._bsv_basis(invoice), (0, Decimal(0)))

    def test_a_booked_refund_of_a_partial_payment_marked_settled_leaves_what_odoo_still_offers(self):
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(
            invoices=customer_invoice, rate="10000", rate_source="coingecko")
        self.pay(invoice.address, 50000, confirmed=True)
        self.run_check()
        self.run_check(16 * 60)
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_partial"))
        invoice.with_user(self.manager)._bsv_decide("settle")
        self.process()
        self.assertEqual((invoice.status, invoice.exception, invoice.transaction_id.state),
                         ("settled", "marked", "done"))
        self.assertEqual(invoice.transaction_id.amount, 10.0)
        first = self.booked_refund(invoice, amount=4.75)
        self.assertEqual((first.transaction_id.amount, first.fiat_amount, first.covered_sats),
                         (-4.75, 4.75, 47500))
        self.finish(first)
        self.assertEqual(self.Claim._bsv_basis(invoice), (2500, Decimal("0.25")))
        second = self.booked_refund(invoice)
        self.assertEqual((second.transaction_id.amount, second.sats_due), (-5.25, 2500))

    def test_a_custom_amount_of_the_whole_value_in_the_order_currency_releases_a_held_payment(self):
        invoice = self.over_at("34.56", 30010000, 28935186)
        dialog = self.env["payment.bsv.refund.dialog"].create(
            {"invoice_id": invoice.id, "option": "custom"})
        self.assertEqual((dialog.custom_amount, dialog.custom_currency, dialog.overpay_warning),
                         ("10.37", "USD", False))
        dialog.action_confirm()
        claim = invoice.refund_ids
        self.assertEqual(claim.covered_sats, 30010000)
        self.finish(claim)
        self.assertEqual(claim.sats_due, 30005788)
        self.assertFalse(invoice.bsv_can_refund)
        self.assertEqual((invoice.held, invoice.odoo_target, invoice.transaction_id.state),
                         ("none", "cancel", "cancel"))

    def test_a_custom_amount_below_the_whole_value_covers_only_its_worth(self):
        invoice = self.over_at("34.56", 30010000, 28935186)
        claim = self.new_claim(invoice, "custom", custom_amount="10.36", custom_currency="USD")
        worth = core_amounts.sats_at_current_rate(Decimal("10.36"), Decimal("34.56"))
        self.assertEqual(claim.covered_sats, worth)
        self.assertLess(worth, 30010000)
        self.finish(claim)
        self.assertEqual((invoice.held, invoice.transaction_id.state), ("pos_closed", "pending"))

    def test_a_custom_amount_that_rounds_down_to_the_value_covers_all_of_it(self):
        invoice = self.over_at("10000", 150007, 100000)
        claim = self.new_claim(invoice, "custom", custom_amount="15.00", custom_currency="USD")
        self.assertEqual(claim.covered_sats, 150007)

    def test_a_custom_amount_in_another_currency_covers_what_was_entered_before_the_deduction(self):
        self.env.ref("base.EUR").active = True
        self.rates["EUR"] = "10000"
        invoice, claim = self.returned_in_full(
            "custom", custom_amount="15", custom_currency="EUR", deduction=1)
        self.assertEqual((claim.sats_due, claim.covered_sats), (148500, 150000))
        self.assertEqual((invoice.held, invoice.odoo_target, invoice.transaction_id.state),
                         ("none", "cancel", "cancel"))

    def test_a_custom_amount_in_another_currency_never_covers_more_than_is_left(self):
        self.env.ref("base.EUR").active = True
        self.rates["EUR"] = "10000"
        invoice = self.partial()
        claim = self.new_claim(invoice, "custom", custom_amount="6", custom_currency="EUR")
        self.address_in(claim)
        self.approve(claim)
        self.assertEqual((claim.sats_due, claim.covered_sats), (60000, 40000))
        invoice = self.over()
        claim = self.new_claim(invoice, "custom", custom_amount="5", custom_currency="EUR", deduction=10)
        self.address_in(claim, OTHER_ADDRESS)
        self.approve(claim)
        self.assertEqual((claim.sats_due, claim.covered_sats), (45000, 50000))

    def test_a_held_payment_is_released_when_a_later_output_is_gone_after_the_refund(self):
        invoice = self.over(held=True)
        later = self.pay(invoice.address, 30000)
        self.run_check(11 * 60)
        self.assertEqual(invoice.received_sats, 180000)
        claim = self.new_claim(invoice, "custom", custom_amount="0.0015", custom_currency="BSV")
        self.address_in(claim)
        refund = self.pay(claim.refund_address, int(claim.sats_due))
        self.mc.main.mine([refund])
        self.run_check()
        claim.with_user(self.manager).action_mark_paid()
        self.run_check()
        self.process()
        self.assertEqual(claim.state, "done")
        self.assertEqual((invoice.held, invoice.refunded_sats), ("pos_closed", 150000))
        self.mc.main.mempool.remove(later.txid)
        for _ in range(3):
            self.run_check(11 * 60)
        self.process()
        self.assertEqual((invoice.received_sats, invoice.status), (150000, "settled"))
        self.assertEqual((invoice.held, invoice.odoo_target, invoice.transaction_id.state),
                         ("none", "cancel", "cancel"))

    def stale_release(self, update):
        """A held payment whose done refund covers it, while a decision commits meanwhile."""
        invoice = self.over(held=True)
        self.Claim.create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "rate_then",
            "sats_due": 150000, "covered_sats": 150000, "state": "done", "txid": "ab" * 32})
        self.env.flush_all()
        self.assertEqual((invoice.status, invoice.held, invoice.received_sats, invoice.refunded_sats,
                          bool(invoice.accepted_at)), ("settled", "pos_closed", 150000, 150000, False))
        self.env.cr.execute(
            "UPDATE payment_bsv_invoice SET %s, odoo_target_seq = odoo_target_seq + 1 WHERE id = %%s" % update,
            (invoice.id,))
        with patch.object(type(invoice), "invalidate_recordset", lambda self, *a, **k: None):
            invoice._bsv_end_returned_payment()
        self.env.invalidate_all()
        return invoice

    def test_the_release_does_not_overwrite_a_payment_accepted_meanwhile(self):
        invoice = self.stale_release("accepted_at = now(), held = 'none', odoo_target = 'done'")
        self.assertEqual((invoice.held, invoice.odoo_target), ("none", "done"))

    def test_the_release_does_not_overwrite_a_payment_made_invalid_meanwhile(self):
        invoice = self.stale_release("status = 'invalid', odoo_target = 'error'")
        self.assertEqual((invoice.status, invoice.odoo_target, invoice.held), ("invalid", "error", "pos_closed"))
