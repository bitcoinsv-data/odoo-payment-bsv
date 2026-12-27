"""Payments from the first listing to the Odoo transaction state, through `_record`."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from ._check_case import CheckCase
from ._handout_case import HandoutCase


class FlowCase(CheckCase):
    """Main network: two families count, and the Broadcaster check runs."""

    network = "main"

    def setUp(self):
        super().setUp()
        self.sync()
        # The notes the module puts on the linked documents, as `(transaction id, text)`.
        self.notes = []
        model = type(self.env["payment.transaction"])
        original = model._log_message_on_linked_documents

        def spy(tx, message):
            self.notes.append((tx.id, message))
            return original(tx, message)

        self.enterContext(patch.object(model, "_log_message_on_linked_documents", spy))

    def mail_to(self, address):
        return self.env["mail.mail"].search([("email_to", "like", address)])

    def merchant_alerts(self, invoice):
        """The notes of the module for this payment (never a to-do and never an email)."""
        return [text for tx_id, text in self.notes
                if tx_id == invoice.transaction_id.id and text.startswith("Bitcoin SV: ")]

    def replaced_lines(self, invoice):
        """The "has been replaced" lines on the payment record."""
        return invoice.message_ids.filtered(
            lambda m: "has been replaced." in (m.body or "")).mapped("body")

    def settle(self, invoice):
        """The Mark settled button: the decision a manager confirms, then Odoo processes it."""
        manager = new_test_user(
            self.env, login="bsv_settle_manager",
            groups="base.group_user,account.group_account_manager")
        invoice.with_user(manager)._bsv_decide("settle")
        self.env.invalidate_all()
        self.process()

    def mark(self, invoice, target, **extra):
        """What a merchant button does: write a decision and let Odoo process it."""
        values = {
            "odoo_target": target, "accepted_by": self.env.user.id,
            "accepted_at": fields.Datetime.now(),
        }
        values.update(extra)
        invoice._bsv_apply_target(values)
        self.env.invalidate_all()


@tagged("post_install", "-at_install", "payment_bsv")
class TestStatusRows(FlowCase):
    """The rows of the status table, each followed to the Odoo transaction."""

    def test_new_payment_stays_draft(self):
        invoice = self.make_payment()
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("new", "none", "draft"))
        self.assertTrue(invoice.watching)
        self.assertEqual(self.state(invoice), "draft")
        self.assertFalse(invoice.unusual)
        self.assertFalse(self.merchant_alerts(invoice))

    def test_paid_then_confirmed_settles_and_the_transaction_is_done(self):
        invoice = self.make_payment()
        paid = self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception), ("processing", "none"))
        self.assertEqual((invoice.odoo_target, invoice.odoo_target_seq), ("pending", 1))
        self.assertEqual(self.state(invoice), "draft")
        self.process()
        self.assertEqual(self.state(invoice), "pending")
        tx = invoice.transaction_id
        self.assertEqual(tx.state_message,
                         "Bitcoin SV: Your payment has been received and is now processing.")
        self.assertEqual(tx.provider_reference, paid.txid)
        self.mc.main.mine()
        self.run_check()
        self.assertEqual((invoice.status, invoice.odoo_target, invoice.odoo_target_seq),
                         ("settled", "done", 2))
        self.assertEqual(invoice.held, "none")
        self.assertTrue(invoice.settled_at)
        self.assertEqual(invoice.output_ids.mapped("confirmations"), [1])
        self.assertTrue(invoice.output_ids.counted_at_settlement)
        self.assertTrue(invoice.watching)
        self.assertEqual(invoice.next_check_at, self.clock + timedelta(seconds=600))
        self.process()
        self.assertEqual(tx.state, "done")
        self.assertFalse(tx.state_message)
        self.assertEqual(tx.provider_reference, paid.txid)

    def test_partial_payment_then_the_rest_before_expiry(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 40000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("new", "paid_partial", "draft"))
        self.assertEqual(invoice.received_sats, 40000)
        self.assertTrue(invoice.unusual)
        self.process()
        self.assertEqual(self.state(invoice), "draft")
        # New + Paid partial: no note, no email, no state message.
        self.assertFalse(self.merchant_alerts(invoice))
        self.assertFalse(self.mail_to("customer@example.com"))
        self.assertFalse(invoice.transaction_id.state_message)
        self.pay(invoice.address, 60000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("processing", "none", "pending"))
        self.assertEqual(invoice.received_sats, 100000)
        self.assertEqual(invoice.full_at, self.clock)

    def test_expired_without_payment_cancels_the_transaction(self):
        invoice = self.make_payment()
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "none", "cancel"))
        self.process()
        self.assertEqual(self.state(invoice), "cancel")
        self.assertTrue(invoice.watching)
        self.assertFalse(invoice.unusual)
        self.assertEqual(self.merchant_alerts(invoice), ["Bitcoin SV: Invoice Expired"])

    def test_a_payment_sent_after_the_last_regular_check_is_read_one_minute_before_expiry(self):
        invoice = self.make_payment()
        self.run_check(13 * 60 + 50)
        self.assertEqual(invoice.next_check_at, invoice.expires_at - timedelta(seconds=60))
        self.pay(invoice.address, 100000)
        self.run_check(10)
        self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"))
        self.assertTrue(invoice.output_ids.on_time)

    def test_a_new_payment_checked_in_the_last_minute_expires_ten_seconds_after_expiry(self):
        invoice = self.make_payment()
        self.run_check(14 * 60 + 20)
        self.assertEqual(invoice.next_check_at, invoice.expires_at + timedelta(seconds=10))
        self.run_check(40)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))
        self.run_check(10)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))

    def test_expired_with_partial_payment_writes_one_note_and_cancels(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 40000)
        self.run_check()
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_partial"))
        self.process()
        self.assertEqual(self.state(invoice), "cancel")
        text = "Bitcoin SV: Invoice expired with partial payments"
        self.assertEqual(invoice.transaction_id.state_message, text)
        self.assertEqual(self.merchant_alerts(invoice), [text])
        self.run_check(60)
        self.assertEqual(self.merchant_alerts(invoice), [text])

    def test_full_payment_after_expiry_is_paid_late_and_stays_cancelled(self):
        invoice = self.make_payment()
        self.run_check(16 * 60)
        self.process()
        self.pay(invoice.address, 100000)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "paid_late", "cancel"))
        self.assertFalse(invoice.output_ids.on_time)
        self.process()
        self.assertEqual(self.state(invoice), "cancel")
        self.assertEqual(
            invoice.transaction_id.state_message,
            "Bitcoin SV: Invoice was paid after expiration")
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertFalse(self.mail_to("customer@example.com"))
        self.assertEqual(invoice.odoo_target, "cancel")

    def test_first_partial_money_after_expiry_puts_the_partial_payment_message_on_the_cancelled_transaction(self):
        invoice = self.make_payment()
        self.run_check(16 * 60)
        self.process()
        self.assertEqual(self.state(invoice), "cancel")
        self.assertEqual(invoice.transaction_id.state_message, "Bitcoin SV: Invoice Expired")
        self.pay(invoice.address, 40000)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "paid_partial", "cancel"))
        self.process()
        self.assertEqual(self.state(invoice), "cancel")
        self.assertEqual(
            invoice.transaction_id.state_message,
            "Bitcoin SV: Invoice expired with partial payments")

    def test_mark_settled_moves_a_cancelled_transaction_to_done_at_once(self):
        invoice = self.make_payment()
        self.run_check(16 * 60)
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(60)
        self.process()
        self.assertEqual(self.state(invoice), "cancel")
        invoice.output_ids.counted_at_settlement = True
        self.mark(invoice, "done", status="settled", exception="marked",
                  settled_at=fields.Datetime.now())
        # The result reached the Odoo transaction without a later processing run.
        self.assertEqual(self.state(invoice), "done")
        self.assertFalse(self.env["payment.data"].search([("transaction_id", "=", invoice.transaction_id.id)]))
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "marked", "done"))

    def test_a_payment_does_not_expire_while_no_data_service_answers(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000, confirmed=True)
        self.mc.fail("bsva", "timeout", only="addresses/history")
        self.mc.fail("bananablocks", "timeout", only="addresses/history")
        self.run_check(60)
        self.assertEqual(invoice.expiry_height, self.mc.main.tip.height)
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.odoo_target, invoice.delayed), ("new", "draft", True))
        self.mc.heal()
        self.run_check(60)
        output = invoice.output_ids
        self.assertTrue(output.first_mined)
        self.assertTrue(output.on_time)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("processing", "none", "pending"))
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("settled", "none"))
        self.process()
        self.assertEqual(self.state(invoice), "done")

    def test_overpayment_before_settlement_is_done_with_the_overpayment_message(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 150000, confirmed=True)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception, invoice.held, invoice.odoo_target),
                         ("settled", "paid_over", "none", "done"))
        self.process()
        tx = invoice.transaction_id
        self.assertEqual(tx.state, "done")
        text = "Bitcoin SV: This is an overpayment of the initial amount."
        self.assertEqual(tx.state_message, text)
        self.assertEqual(self.merchant_alerts(invoice), [text])
        self.assertTrue(invoice.unusual)
        self.run_check(60)
        self.assertEqual(invoice.odoo_target, "done")

    def test_more_money_after_done_raises_the_received_total_and_gets_one_note(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual(self.state(invoice), "done")
        self.assertFalse(self.merchant_alerts(invoice))
        self.pay(invoice.address, 5000, confirmed=True)
        self.run_check(600)
        self.assertEqual((invoice.status, invoice.exception, invoice.held, invoice.odoo_target),
                         ("settled", "none", "none", "done"))
        self.assertEqual(invoice.received_sats, 105000)
        self.assertEqual(invoice.odoo_target_seq, 1)
        self.process()
        self.assertEqual(self.state(invoice), "done")
        self.assertEqual(len(self.merchant_alerts(invoice)), 1)
        self.assertTrue(invoice.unusual)

    def test_a_payment_for_a_cancelled_invoice_is_done_like_any_settled_payment(self):
        customer_invoice = self.make_customer_invoice()
        customer_invoice.button_draft()
        customer_invoice.button_cancel()
        invoice = self.make_payment(invoices=customer_invoice)
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual((invoice.status, invoice.held, invoice.odoo_target),
                         ("settled", "none", "done"))
        self.assertFalse(invoice.unusual)
        self.process()
        self.assertEqual(self.state(invoice), "done")
        self.assertEqual(invoice.transaction_id.payment_id.state, "paid")
        self.assertEqual(customer_invoice.state, "cancel")

    def test_processing_at_monitoring_end_becomes_invalid(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        self.process()
        self.run_check((15 + 1440) * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("invalid", "error"))
        # The money is counted and not settled: it keeps being checked until a block settles it or it drops.
        self.assertTrue(invoice.watching)
        self.assertEqual((invoice.received_sats, invoice.settled_sats), (100000, 0))
        self.process()
        self.assertEqual(self.state(invoice), "error")
        self.assertTrue(invoice.unusual)
        self.assertEqual(self.merchant_alerts(invoice)[-1], "Bitcoin SV: Invoice has payments that failed to confirm on time")

    def test_processing_that_loses_its_transaction_goes_back_to_new(self):
        invoice = self.make_payment(speed="2")
        tx = self.pay(invoice.address, 100000)
        self.run_check()
        self.process()
        self.assertEqual(self.state(invoice), "pending")
        self.mc.main.mempool.remove(tx.txid)
        output = invoice.output_ids
        self.run_check(60)
        self.assertTrue(output.gone_seen_at)
        self.run_check(60)
        self.assertFalse(output.gone)
        self.run_check(660)
        self.assertTrue(output.gone)
        # The transaction drops out of the total. The payment is New again and the customer can
        # still pay. Odoo's transaction stays pending. No alert is sent.
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target, invoice.received_sats),
                         ("new", "none", "pending", 0))
        self.assertEqual(invoice.odoo_target_seq, 1)
        self.assertEqual(len(self.replaced_lines(invoice)), 1)
        self.assertIn(tx.txid, self.replaced_lines(invoice)[0])
        # Only the earlier Processing message: losing the transaction sends nothing.
        self.assertEqual(self.merchant_alerts(invoice),
                         ["Bitcoin SV: Your payment has been received and is now processing."])
        self.assertEqual((invoice.status, invoice.odoo_target, invoice.odoo_target_seq), ("new", "pending", 1))
        self.process()
        self.assertEqual(self.state(invoice), "pending")
        # A transaction that was there in time is waited for: a data service can lose it for a while.
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.odoo_target, invoice.delayed), ("new", "pending", True))
        # At the end of the monitoring time the payment expires, with the transaction cancelled.
        self.run_check((15 + 1440) * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))

    def test_processing_that_loses_one_of_two_transactions_is_new_with_paid_partial(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 40000)
        lost = self.pay(invoice.address, 70000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception), ("processing", "paid_over"))
        self.mc.main.mempool.remove(lost.txid)
        self.run_check(60)
        self.run_check(660)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("new", "paid_partial", "pending"))
        self.assertEqual(invoice.received_sats, 40000)
        # The customer pays the rest and it settles.
        self.pay(invoice.address, 60000, confirmed=True)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("settled", "none"))
        self.process()
        self.assertEqual(self.state(invoice), "done")


@tagged("post_install", "-at_install", "payment_bsv")
class TestSpeedPolicies(FlowCase):

    def test_is_unconfirmed_settles_on_a_final_accepted_output(self):
        invoice = self.make_payment(speed="0")
        self.pay(invoice.address, 100000)
        self.run_check()
        output = invoice.output_ids
        self.assertEqual(output.double_spend_state, "accepted")
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))
        self.assertEqual(output.confirmations, 0)

    def test_is_unconfirmed_waits_while_the_verdict_is_pending(self):
        invoice = self.make_payment(speed="0")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "RECEIVED"
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "pending")
        self.assertEqual(invoice.status, "processing")
        self.mc.arc_status[tx.txid] = "SEEN_ON_NETWORK"
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")
        self.assertEqual(invoice.status, "settled")

    def test_is_unconfirmed_assumes_no_double_spend_when_no_verdict_is_available(self):
        invoice = self.make_payment(speed="0")
        self.pay(invoice.address, 100000)
        body = b'{"txStatus": "REJECTED", "extraInfo": "no network verdict after 288 retries"}'
        self.mc.arc_post_reply["arc_gp"] = (202, {}, body)
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "unavailable")
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))
        self.assertEqual(invoice.output_ids.confirmations, 0)

    def _assert_rejection_drops_the_transaction(self, invoice):
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        self.assertEqual((invoice.status, invoice.exception, invoice.received_sats),
                         ("new", "none", 0))
        self.process()
        self.assertEqual(self.state(invoice), "draft")

    def test_is_unconfirmed_rejected_463_drops_the_transaction(self):
        invoice = self.make_payment(speed="0")
        self.pay(invoice.address, 100000)
        body = b'{"status": 463, "txStatus": "REJECTED", "extraInfo": "rejected"}'
        self.mc.arc_post_reply["arc_gp"] = (202, {}, body)
        self._assert_rejection_drops_the_transaction(invoice)

    def test_is_unconfirmed_rejected_465_drops_the_transaction(self):
        invoice = self.make_payment(speed="0")
        self.pay(invoice.address, 100000)
        body = b'{"status": 465, "txStatus": "REJECTED", "extraInfo": "fee too low"}'
        self.mc.arc_post_reply["arc_gp"] = (202, {}, body)
        self._assert_rejection_drops_the_transaction(invoice)

    def test_is_unconfirmed_post_400_code_465_drops_the_transaction(self):
        invoice = self.make_payment(speed="0")
        self.pay(invoice.address, 100000)
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 465}')
        self._assert_rejection_drops_the_transaction(invoice)

    def test_is_unconfirmed_conflict_drops_the_transaction(self):
        invoice = self.make_payment(speed="0")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "DOUBLE_SPEND_ATTEMPTED"
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        self.assertEqual((invoice.status, invoice.exception, invoice.received_sats),
                         ("new", "none", 0))
        self.assertEqual(len(self.replaced_lines(invoice)), 1)
        self.process()
        self.assertEqual(self.state(invoice), "draft")
        self.assertFalse(self.merchant_alerts(invoice))
        # Mined after all: it counts again.
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.received_sats), ("settled", 100000))
        self.assertEqual(len(self.replaced_lines(invoice)), 1)

    def _refused_at_speed_one(self):
        invoice = self.make_payment(speed="1")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 465}')
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))
        self.mc.arc_post_reply.clear()
        return invoice, tx

    def test_a_refused_transaction_counts_again_when_a_later_answer_accepts_it(self):
        invoice, _tx = self._refused_at_speed_one()
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")
        self.assertEqual((invoice.status, invoice.received_sats), ("processing", 100000))

    def test_a_refused_transaction_is_counted_when_it_is_mined(self):
        invoice, _tx = self._refused_at_speed_one()
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 465}')
        self.mc.arc_post_reply["arc_bsva_eu"] = (400, {}, b'{"status": 465}')
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        self.assertEqual(invoice.status, "new")
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual(invoice.output_ids.confirmations, 1)
        self.assertEqual((invoice.status, invoice.received_sats), ("settled", 100000))

    def test_a_refused_transaction_is_not_asked_again_within_a_minute(self):
        invoice, _tx = self._refused_at_speed_one()
        self.mc.requests.clear()
        self.run_check(30)
        self.assertFalse([r for r in self.mc.requests if r["service"] in ("arc_gp", "arc_bsva_eu")])
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        self.run_check(30)
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")

    def test_the_last_ask_about_a_refused_transaction_is_kept_on_the_output(self):
        invoice, _tx = self._refused_at_speed_one()
        output = invoice.output_ids
        self.assertEqual(output.double_spend_asked_at, self.clock)
        # Another process asked 30 seconds later: the next run here waits for the minute too.
        output.double_spend_asked_at = self.clock + timedelta(seconds=30)
        self.mc.requests.clear()
        self.run_check(60)
        self.assertFalse([r for r in self.mc.requests if r["service"] in ("arc_gp", "arc_bsva_eu")])
        self.assertEqual(output.double_spend_state, "conflict")
        self.run_check(60)
        self.assertEqual(output.double_spend_state, "accepted")
        self.assertEqual(output.double_spend_asked_at, self.clock)

    def _assert_the_conflict_stands(self, invoice):
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        self.assertEqual(invoice.output_ids.double_spend_detail, '["kept"]')
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))
        self.process()
        self.assertEqual(self.state(invoice), "draft")

    def _double_spend_then_recheck_status(self, status):
        invoice = self.make_payment(speed="1")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "DOUBLE_SPEND_ATTEMPTED"
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        invoice.output_ids.double_spend_detail = '["kept"]'
        for service in ("arc_gp", "arc_bsva_eu"):
            self.mc.arc_get_reply[service] = (status, {}, b"{}")
        self.run_check(60)
        self._assert_the_conflict_stands(invoice)

    def test_a_double_spend_stays_dropped_when_the_recheck_gets_429(self):
        self._double_spend_then_recheck_status(429)

    def test_a_double_spend_stays_dropped_when_the_recheck_gets_503(self):
        self._double_spend_then_recheck_status(503)

    def test_a_double_spend_stays_dropped_when_the_recheck_gets_500(self):
        self._double_spend_then_recheck_status(500)

    def test_a_refusal_stays_dropped_when_the_recheck_post_fails(self):
        invoice, _tx = self._refused_at_speed_one()
        invoice.output_ids.double_spend_detail = '["kept"]'
        for service in ("arc_gp", "arc_bsva_eu"):
            self.mc.arc_post_reply[service] = (500, {}, b"{}")
        self.run_check(60)
        self._assert_the_conflict_stands(invoice)

    def test_a_double_spend_recheck_with_a_status_replaces_the_answer(self):
        invoice = self.make_payment(speed="1")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "DOUBLE_SPEND_ATTEMPTED"
        self.run_check()
        self.mc.arc_status.clear()
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")
        self.assertEqual((invoice.status, invoice.received_sats), ("processing", 100000))

    def test_a_policy_of_two_confirmations(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual(invoice.status, "settled")
        self.assertEqual(invoice.output_ids.mapped("confirmations"), [2])


    def test_an_unconfirmed_extra_payment_does_not_hold_back_a_payment_confirmed_in_full(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        extra = self.pay(invoice.address, 1000)
        self.run_check(60)
        self.assertEqual(invoice.status, "processing")
        # One more block confirms the first payment twice. The extra payment stays in the mempool.
        self.mc.main.mine(txs=[])
        self.run_check(60)
        self.assertIn(extra.txid, self.mc.main.mempool)
        self.assertEqual((invoice.status, invoice.exception), ("settled", "paid_over"))
        self.run_check((15 + 1440) * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))


@tagged("post_install", "-at_install", "payment_bsv")
class TestSettledNeverMovesBack(FlowCase):
    """A settled payment stays settled and done, even when its transaction disappears."""

    def settled_with_payment(self):
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(invoices=customer_invoice)
        tx = self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.process()
        return invoice, tx

    def lose_the_block(self, tx):
        self.mc.main.reorg(1, blocks=2, requeue=False)
        # A settled payment is checked every 10 minutes: the first run takes the reorganisation,
        # the second sees the transaction missing and the third, 10 minutes later, is sure.
        for _ in range(3):
            self.run_check(600)

    def test_a_gone_output_after_done_changes_nothing_but_the_log_line(self):
        invoice, tx = self.settled_with_payment()
        transaction = invoice.transaction_id
        self.assertEqual(transaction.state, "done")
        first_payment = transaction.payment_id
        self.assertEqual(first_payment.state, "paid")
        self.mc.main.reorg(1, blocks=2, requeue=False)
        self.run_check(600)
        self.assertEqual(invoice.status, "settled")
        self.assertFalse(invoice.output_ids.block_hash)
        self.assertFalse(invoice.output_ids.gone_seen_at)
        self.run_check(600)
        self.assertTrue(invoice.output_ids.gone_seen_at)
        self.assertFalse(invoice.output_ids.gone)
        self.assertEqual(invoice.status, "settled")
        self.run_check(300)
        self.assertFalse(invoice.output_ids.gone)
        self.run_check(600)
        self.assertTrue(invoice.output_ids.gone)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "none", "done"))
        self.assertEqual(invoice.odoo_target_seq, 1)
        self.process()
        transaction.invalidate_recordset()
        self.assertEqual(transaction.state, "done")
        self.assertEqual(first_payment.state, "paid")
        self.assertFalse(invoice.unusual)
        self.assertFalse(self.merchant_alerts(invoice))
        self.assertEqual(len(self.replaced_lines(invoice)), 1)
        self.assertIn(tx.txid, self.replaced_lines(invoice)[0])

    def test_a_relisted_output_clears_the_gone_flags(self):
        invoice, tx = self.settled_with_payment()
        self.lose_the_block(tx)
        self.assertEqual(invoice.status, "settled")
        self.assertTrue(invoice.output_ids.gone)
        self.assertEqual(len(self.replaced_lines(invoice)), 1)
        self.mc.main.add_to_mempool(tx)
        self.run_check(600)
        output = invoice.output_ids
        self.assertFalse(output.gone or output.gone_seen_at or output.replaced_noted)
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))
        self.assertEqual(invoice.received_sats, 100000)
        self.assertEqual(len(self.replaced_lines(invoice)), 1)

    def test_marked_settled_then_gone_stays_settled(self):
        invoice = self.make_payment()
        self.run_check(16 * 60)
        tx = self.pay(invoice.address, 100000)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.settle(invoice)
        self.assertEqual(self.state(invoice), "done")
        self.mc.main.mempool.remove(tx.txid)
        for seconds in (60, 600):
            self.run_check(seconds)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "marked", "done"))
        self.process()
        self.assertEqual(self.state(invoice), "done")

    def test_a_gone_output_needs_both_families_to_answer_reliably(self):
        invoice, tx = self.settled_with_payment()
        self.mc.main.reorg(1, blocks=2, requeue=False)
        self.mc.fail("bananablocks", "unreliable")
        for _ in range(4):
            self.run_check(600)
        self.assertFalse(invoice.output_ids.gone_seen_at)
        self.assertEqual(invoice.status, "settled")

    def test_a_reorg_in_the_same_run_does_not_start_the_gone_count(self):
        invoice, tx = self.settled_with_payment()
        self.mc.main.reorg(1, blocks=2, requeue=False)
        self.run_check(600)
        self.assertFalse(invoice.output_ids.gone_seen_at)


@tagged("post_install", "-at_install", "payment_bsv")
class TestProcessingErrors(FlowCase):

    def test_an_exception_in_apply_updates_keeps_the_payment_data_row(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.odoo_target, "pending")
        tx_class = type(invoice.transaction_id)
        with patch.object(tx_class, "_set_pending", side_effect=RuntimeError("boom")), \
                mute_logger("odoo.addons.payment.models.payment_data",
                            "odoo.addons.payment_bsv.models.payment_transaction",
                            "odoo.addons.base.models.ir_cron"):
            self.process()
        rows = self.env["payment.data"].search([("transaction_id", "=", invoice.transaction_id.id)])
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows.errored)
        self.assertIn("boom", rows.error_traceback)
        self.assertEqual(self.state(invoice), "draft")

    def test_extract_amount_data(self):
        invoice = self.make_payment()
        tx = invoice.transaction_id
        self.assertEqual(tx._extract_amount_data({}), {"amount": 10.0, "currency_code": tx.currency_id.name})
        refund = self.env["payment.transaction"].create({
            "provider_id": tx.provider_id.id, "payment_method_id": tx.payment_method_id.id,
            "amount": -4.0, "currency_id": tx.currency_id.id, "partner_id": tx.partner_id.id,
            "reference": "BSV-REFUND-1", "operation": "refund", "source_transaction_id": tx.id,
        })
        self.assertEqual(refund._extract_amount_data({}),
                         {"amount": 4.0, "currency_code": tx.currency_id.name})

    def test_every_target_change_counts_up_the_sequence(self):
        invoice = self.make_payment()
        self.run_check(16 * 60)
        self.assertEqual((invoice.odoo_target, invoice.odoo_target_seq), ("cancel", 1))
        self.run_check(60)
        self.assertEqual(invoice.odoo_target_seq, 1)
        self.mark(invoice, "error")
        self.assertEqual(invoice.odoo_target_seq, 2)

    def test_apply_target_runs_the_processing_at_once(self):
        invoice = self.make_payment()
        self.mark(invoice, "pending")
        self.assertEqual(self.state(invoice), "pending")
        self.assertEqual(invoice.odoo_target_seq, 1)
        self.mark(invoice, "done")
        self.assertEqual(self.state(invoice), "done")
        self.assertEqual(invoice.odoo_target_seq, 2)

    def test_a_target_of_draft_changes_nothing_in_odoo(self):
        invoice = self.make_payment()
        self.mark(invoice, "draft")
        self.assertEqual(self.state(invoice), "draft")


@tagged("post_install", "-at_install", "payment_bsv")
class TestAlertsAndEmails(FlowCase):

    def test_a_part_payment_before_expiry_sends_nothing(self):
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(invoices=customer_invoice)
        self.pay(invoice.address, 40000)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception), ("new", "paid_partial"))
        self.assertFalse(self.merchant_alerts(invoice))
        self.assertFalse(self.env["mail.activity"].search([("res_model", "=", "payment.bsv.invoice")]))
        self.assertFalse(self.mail_to("merchant@example.com"))
        self.assertFalse(self.mail_to("customer@example.com"))
        bodies = customer_invoice.message_ids.mapped("body")
        self.assertFalse(any("Bitcoin SV" in (body or "") for body in bodies))

    def test_one_case_creates_a_note_with_the_state_message_and_nothing_else(self):
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(invoices=customer_invoice)
        self.pay(invoice.address, 100000)
        self.run_check()
        text = "Bitcoin SV: Your payment has been received and is now processing."
        self.assertEqual(self.merchant_alerts(invoice), [text])
        self.assertFalse(self.env["mail.activity"].search([("res_model", "=", "payment.bsv.invoice")]))
        self.assertFalse(self.mail_to("merchant@example.com"))
        bodies = customer_invoice.message_ids.mapped("body")
        self.assertTrue(any(text in body for body in bodies))

    def test_a_note_is_written_when_the_status_or_the_exception_changes_and_for_more_money(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.run_check(60)
        self.run_check(60)
        self.assertEqual(len(self.merchant_alerts(invoice)), 1)
        self.assertEqual(invoice.note_key, "processing/none")
        # Settled has no message. More money after it gets one note, and none when it is mined.
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("settled", "none"))
        self.assertEqual(invoice.note_key, "settled/none")
        self.pay(invoice.address, 10000)
        self.run_check(600)
        self.assertEqual(len(self.merchant_alerts(invoice)), 2)
        self.assertEqual(invoice.note_key, "settled/none")
        self.mc.main.mine()
        self.run_check(600)
        self.assertEqual(len(self.merchant_alerts(invoice)), 2)

    def test_no_customer_email_goes_out_for_a_short_or_late_payment(self):
        for amount, wait in ((40000, 16 * 60), (100000, 16 * 60)):
            invoice = self.make_payment()
            if amount == 100000:
                self.run_check(wait)
                self.pay(invoice.address, amount)
                self.run_check(60)
                self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
            else:
                self.pay(invoice.address, amount)
                self.run_check()
                self.run_check(wait)
                self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_partial"))
            self.assertFalse(self.mail_to("customer@example.com"))
        self.assertNotIn("customer_mail_sent", self.env["payment.bsv.invoice"]._fields)
        for name in ("mail_template_bsv_expired_partial", "mail_template_bsv_paid_late"):
            self.assertFalse(self.env.ref("payment_bsv.%s" % name, raise_if_not_found=False))

    def test_a_conflict_writes_the_replaced_line_and_no_alert(self):
        invoice = self.make_payment(speed="2")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "DOUBLE_SPEND_ATTEMPTED"
        self.run_check()
        self.assertEqual(invoice.status, "new")
        self.assertEqual(len(self.replaced_lines(invoice)), 1)
        self.assertIn(tx.txid, self.replaced_lines(invoice)[0])
        self.assertFalse(self.merchant_alerts(invoice))
        self.mc.main.mine()
        self.run_check(600)
        self.assertEqual(invoice.status, "processing")
        self.assertEqual(len(self.replaced_lines(invoice)), 1)
        self.assertEqual(len(self.merchant_alerts(invoice)), 1)


# === Channels: the flows start at the address hand-out ====================

class ChannelCase(HandoutCase):
    """Main network, live provider: a customer pays an order, an invoice or a POS order."""

    network = "main"

    def pay_in_full(self, invoice, confirmed=False, factor=1):
        return self.pay(invoice.address, int(invoice.expected_sats * factor), confirmed=confirmed)

    def walk_to_settled(self, invoice):
        """Paid in full, seen unconfirmed (Processing), then mined (Settled), each applied."""
        self.pay_in_full(invoice)
        self.run_check()
        self.process()
        self.mc.main.mine()
        self.run_check()
        self.process()

    def require_field(self, model, name, module):
        if model not in self.env or name not in self.env[model]._fields:
            self.skipTest("%s is not installed in this database." % module)

    def make_sale_order(self, website=False, amount=10.0):
        product = self.env["product.product"].create({"name": "Goods", "list_price": amount})
        values = {
            "partner_id": self.env.user.partner_id.id,
            "order_line": [(0, 0, {
                "product_id": product.id, "product_uom_qty": 1, "price_unit": amount,
                "tax_ids": [(6, 0, [])]})],
        }
        if website:
            values["website_id"] = self.env["website"].search([], limit=1).id
        return self.env["sale.order"].create(values)

    def order_payment(self, order, **values):
        return self.handed_out(
            amount=order.amount_total, currency=order.currency_id,
            sale_order_ids=[(6, 0, order.ids)], **values)

    def customer_invoice_payment(self, amount=10.0):
        move = self.make_customer_invoice(amount)
        tx, invoice = self.handed_out(
            amount=amount, reference="%s-1" % move.name, invoice_ids=[(6, 0, move.ids)])
        return move, tx, invoice


@tagged("post_install", "-at_install", "payment_bsv")
class TestWebsiteOrderChannel(ChannelCase):
    """A website shop order."""

    def setUp(self):
        super().setUp()
        self.require_field("sale.order", "website_id", "website_sale")
        self.order = self.make_sale_order(website=True)
        self.tx, self.invoice = self.order_payment(self.order)

    def test_the_order_follows_the_payment_to_confirmed(self):
        self.assertEqual((self.invoice.status, self.tx.state, self.order.state), ("new", "draft", "draft"))
        self.assertEqual(self.invoice._bsv_page_kind(), "new")
        self.pay_in_full(self.invoice)
        self.run_check()
        self.assertEqual(self.invoice.status, "processing")
        self.process()
        # Processing: the quotation is marked sent, nothing is booked.
        self.assertEqual(self.tx.state, "pending")
        self.assertEqual(self.order.state, "sent")
        self.assertFalse(self.tx.payment_id)
        self.assertEqual(self.invoice._bsv_page_kind(), "processing")
        self.mc.main.mine()
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.tx.state), ("settled", "done"))
        self.assertEqual(self.order.state, "sale")
        self.assertEqual(self.tx.payment_id.state, "paid")
        self.assertEqual(self.invoice._bsv_page_kind(), "settled")
        self.assertFalse(self.tx.state_message)

    def test_paid_more_than_expected_confirms_the_order_with_the_overpayment_message(self):
        self.pay_in_full(self.invoice, confirmed=True, factor=1.5)
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.exception, self.invoice.held),
                         ("settled", "paid_over", "none"))
        self.assertEqual(self.tx.state, "done")
        self.assertEqual(self.order.state, "sale")
        self.assertEqual(
            self.tx.state_message,
            "Bitcoin SV: This is an overpayment of the initial amount.")
        # The order amount is booked, not the amount received.
        self.assertEqual(self.tx.payment_id.amount, self.order.amount_total)

    def test_an_order_cancelled_meanwhile_is_done_and_stays_cancelled(self):
        self.order._action_cancel()
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.held), ("settled", "none"))
        self.assertEqual(self.tx.state, "done")
        self.assertEqual(self.order.state, "cancel")
        self.assertEqual(self.tx.payment_id.state, "paid")
        self.assertFalse(self.invoice.unusual)

    def test_nothing_paid_expires_and_a_new_invoice_can_start(self):
        self.run_check(16 * 60)
        self.process()
        self.assertEqual((self.invoice.status, self.tx.state), ("expired", "cancel"))
        self.assertEqual(self.invoice._bsv_page_kind(), "expired")
        self.assertEqual(self.order.state, "draft")
        # A new attempt for the same order can start at once.
        self.heal()
        tx, invoice = self.order_payment(self.order)
        self.assertNotEqual(invoice.address, self.invoice.address)
        self.walk_to_settled(invoice)
        self.assertEqual((tx.state, self.order.state), ("done", "sale"))

    def test_a_part_paid_invoice_expires_on_the_expired_screen(self):
        self.pay_in_full(self.invoice, factor=0.4)
        self.run_check()
        self.run_check(16 * 60)
        self.assertEqual((self.invoice.status, self.invoice.exception), ("expired", "paid_partial"))
        self.assertEqual(self.invoice._bsv_page_kind(), "expired")

    def test_mark_settled_after_a_cancel_settles_the_payment(self):
        self.run_check(16 * 60)
        self.process()
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(60)
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.exception), ("expired", "paid_late"))
        self.assertEqual(self.invoice._bsv_page_kind(), "expired")
        self.assertEqual(self.tx.state, "cancel")
        # website_sale rewrote the landing route when the transaction was cancelled.
        self.assertIn("payment_msg", self.tx.landing_route)
        self.invoice.output_ids.counted_at_settlement = True
        self.mark(self.invoice, "done", status="settled", exception="marked",
                  settled_at=fields.Datetime.now())
        self.assertEqual(self.tx.state, "done")
        self.assertEqual(self.order.state, "sale")
        self.assertEqual(self.invoice._bsv_page_kind(), "settled")

    def test_a_pending_payment_does_not_block_a_second_one_for_the_same_order(self):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        self.assertEqual(self.tx.state, "pending")
        again = self.new_transaction(
            amount=self.order.amount_total, currency=self.order.currency_id,
            sale_order_ids=[(6, 0, self.order.ids)])
        # Odoo's own guards apply; the module adds no refusal of its own.
        self.hand_out(again)
        self.assertTrue(again._bsv_invoice())


@tagged("post_install", "-at_install", "payment_bsv")
class TestSaleOrderChannel(ChannelCase):
    """A sale order paid from the customer portal."""

    def setUp(self):
        super().setUp()
        self.require_field("payment.transaction", "sale_order_ids", "sale")
        self.order = self.make_sale_order()
        self.tx, self.invoice = self.order_payment(self.order)

    def test_the_order_is_confirmed_and_the_page_follows(self):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        self.assertEqual((self.tx.state, self.order.state), ("pending", "sent"))
        self.assertEqual(self.invoice._bsv_page_kind(), "processing")
        self.mc.main.mine()
        self.run_check()
        self.process()
        self.assertEqual((self.tx.state, self.order.state), ("done", "sale"))
        self.assertEqual(self.invoice._bsv_page_kind(), "settled")

    def test_an_order_paid_by_another_transaction_still_books_the_payment(self):
        other = self.new_transaction(
            amount=self.order.amount_total, currency=self.order.currency_id,
            sale_order_ids=[(6, 0, self.order.ids)])
        self.set_state(other, "done")
        self.assertTrue(self.order._is_paid())
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.held), ("settled", "none"))
        self.assertEqual(self.tx.state, "done")
        self.assertEqual(self.tx.payment_id.state, "paid")

    def test_two_attempts_paid_in_one_block_are_both_done_and_booked(self):
        tx2, invoice2 = self.order_payment(self.order)
        self.pay_in_full(self.invoice, confirmed=True)
        self.pay_in_full(invoice2, confirmed=True)
        self.run_check()
        pair = self.invoice | invoice2
        self.assertEqual(pair.mapped("odoo_target"), ["done", "done"])
        self.assertEqual(pair.mapped("held"), ["none", "none"])
        self.process()
        # Odoo books each money received as a customer payment that can be refunded.
        self.assertEqual(len((self.tx | tx2).filtered(lambda t: t.state == "done")), 2)
        self.assertEqual(len((self.tx | tx2).mapped("payment_id")), 2)

    def test_the_rest_of_an_order_is_paid_after_a_processed_prepayment(self):
        order = self.make_sale_order(amount=100.0)
        tx1, invoice1 = self.handed_out(
            amount=30.0, currency=order.currency_id, sale_order_ids=[(6, 0, order.ids)])
        self.walk_to_settled(invoice1)
        self.assertEqual(tx1.state, "done")
        self.assertFalse(order._is_paid())
        tx2, invoice2 = self.handed_out(
            amount=70.0, currency=order.currency_id, sale_order_ids=[(6, 0, order.ids)])
        self.walk_to_settled(invoice2)
        self.assertEqual((invoice2.odoo_target, invoice2.held), ("done", "none"))
        self.assertEqual(tx2.state, "done")
        self.assertTrue(order._is_paid())

    def test_the_rest_of_an_order_is_not_held_while_the_prepayment_is_unprocessed(self):
        order = self.make_sale_order(amount=100.0)
        tx1, invoice1 = self.handed_out(
            amount=30.0, currency=order.currency_id, sale_order_ids=[(6, 0, order.ids)])
        tx2, invoice2 = self.handed_out(
            amount=70.0, currency=order.currency_id, sale_order_ids=[(6, 0, order.ids)])
        self.pay_in_full(invoice1, confirmed=True)
        self.pay_in_full(invoice2, confirmed=True)
        self.run_check()
        self.assertEqual((invoice1.odoo_target, invoice2.odoo_target), ("done", "done"))
        self.process()
        self.assertEqual((tx1.state, tx2.state), ("done", "done"))

    def test_a_draft_attempt_that_already_holds_money_does_not_block_a_second_payment(self):
        self.pay_in_full(self.invoice, factor=0.3)
        self.run_check(30)
        self.assertEqual((self.invoice.exception, self.tx.state), ("paid_partial", "draft"))
        again = self.new_transaction(
            amount=self.order.amount_total, currency=self.order.currency_id,
            sale_order_ids=[(6, 0, self.order.ids)])
        self.hand_out(again)
        self.assertTrue(again._bsv_invoice())


@tagged("post_install", "-at_install", "payment_bsv")
class TestInvoiceChannel(ChannelCase):
    """A customer invoice paid from the portal. Works on the invoicing-only database."""

    def setUp(self):
        super().setUp()
        self.move, self.tx, self.invoice = self.customer_invoice_payment()

    def test_a_reference_with_a_slash_is_reached_by_id(self):
        self.assertIn("/", self.tx.reference)
        values = self.hand_out(self.new_transaction(reference="INV/2026/00009-2"))
        self.assertNotIn("INV", values["api_url"])

    def test_the_second_installment_of_an_invoice_is_paid_after_the_first_is_processed(self):
        move = self.make_customer_invoice(100.0)
        tx1, invoice1 = self.handed_out(
            amount=30.0, reference="%s-p1" % move.name, invoice_ids=[(6, 0, move.ids)])
        self.walk_to_settled(invoice1)
        self.assertEqual(tx1.state, "done")
        self.assertNotIn(move.payment_state, ("paid", "in_payment"))
        tx2, invoice2 = self.handed_out(
            amount=70.0, reference="%s-p2" % move.name, invoice_ids=[(6, 0, move.ids)])
        self.walk_to_settled(invoice2)
        self.assertEqual((invoice2.odoo_target, invoice2.held), ("done", "none"))
        self.assertEqual(tx2.state, "done")
        self.assertIn(move.payment_state, ("paid", "in_payment"))

    def test_two_attempts_for_one_invoice_paid_in_one_block_post_two_payments(self):
        tx2, invoice2 = self.handed_out(
            amount=10.0, reference="%s-2" % self.move.name, invoice_ids=[(6, 0, self.move.ids)])
        self.pay_in_full(self.invoice, confirmed=True)
        self.pay_in_full(invoice2, confirmed=True)
        self.run_check()
        pair = self.invoice | invoice2
        self.assertEqual(pair.mapped("odoo_target"), ["done", "done"])
        self.process()
        self.assertEqual(len((self.tx | tx2).filtered(lambda t: t.state == "done")), 2)
        self.assertEqual(len((self.tx | tx2).mapped("payment_id")), 2)
        self.assertIn(self.move.payment_state, ("paid", "in_payment"))

    def test_the_payment_is_posted_and_reconciled_with_the_invoice(self):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        self.assertEqual(self.tx.state, "pending")
        self.assertEqual(self.move.amount_paid, 0, "a pending payment is not counted as paid")
        self.assertEqual(self.invoice._bsv_page_kind(), "processing")
        self.mc.main.mine()
        self.run_check()
        self.process()
        self.assertEqual(self.tx.state, "done")
        self.assertIn(self.tx.payment_id.state, ("paid", "reconciled"))
        self.assertEqual(self.move.amount_paid, 10.0)
        self.assertIn(self.move.payment_state, ("paid", "in_payment"))
        self.assertEqual(self.invoice._bsv_page_kind(), "settled")

    def test_an_invoice_paid_another_way_still_takes_the_bitcoin_sv_payment(self):
        wizard = self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=self.move.ids).create({})
        wizard._create_payments()
        self.assertIn(self.move.payment_state, ("paid", "in_payment"))
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.held, self.tx.state),
                         ("settled", "none", "done"))
        self.assertEqual(self.tx.payment_id.state, "paid")

    def test_a_pending_payment_does_not_block_a_second_one_and_neither_does_a_cancelled_one(self):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        again = self.new_transaction(invoice_ids=[(6, 0, self.move.ids)])
        self.hand_out(again)
        self.assertTrue(again._bsv_invoice())
        self.set_state(self.tx, "cancel")
        self.assertTrue(self.handed_out(invoice_ids=[(6, 0, self.move.ids)])[1])

    def test_the_documents_of_an_invoicing_only_database(self):
        sale_orders, invoices, pos_order = self.tx._bsv_documents()
        self.assertEqual(invoices, self.move)
        if "sale_order_ids" not in self.tx._fields:
            self.assertEqual((len(sale_orders), len(pos_order)), (0, 0))


@tagged("post_install", "-at_install", "payment_bsv")
class TestPosChannel(ChannelCase):
    """Point of sale online payment."""

    def setUp(self):
        super().setUp()
        self.require_field("payment.transaction", "pos_order_id", "pos_online_payment")
        self.config = self.env["pos.config"].create({"name": "Bitcoin SV shop"})
        self.session = self.env["pos.session"].create({
            "config_id": self.config.id, "user_id": self.env.user.id})
        self.order = self.make_pos_order()
        self.tx, self.invoice = self.handed_out(
            amount=self.order.amount_total, currency=self.order.currency_id,
            pos_order_id=self.order.id, landing_route="/pos/pay/confirmation/%s" % self.order.id)

    def make_pos_order(self, amount=10.0):
        product = self.env["product.product"].create({
            "name": "Coffee", "list_price": amount, "available_in_pos": True})
        return self.env["pos.order"].create({
            "session_id": self.session.id,
            "lines": [(0, 0, {
                "name": "Coffee", "product_id": product.id, "price_unit": amount, "qty": 1.0,
                "discount": 0, "price_subtotal": amount, "price_subtotal_incl": amount})],
            "amount_total": amount, "amount_tax": 0.0, "amount_paid": 0.0, "amount_return": 0.0,
        })

    def pay_by_cash(self):
        cash = self.config.payment_method_ids.filtered(lambda m: m.type == "cash")[:1]
        self.assertTrue(cash, "the shop has a cash method")
        self.order.add_payment({
            "pos_order_id": self.order.id, "amount": self.order.amount_total,
            "payment_method_id": cash.id})
        self.order.action_pos_order_paid()
        self.assertEqual(self.order.state, "paid")

    def test_the_online_payment_is_added_to_a_draft_order_when_settled(self):
        self.assertEqual(self.order.state, "draft")
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        # Processing: the point of sale keeps waiting and the button is not shown.
        self.assertEqual((self.invoice.status, self.tx.state), ("processing", "pending"))
        self.assertFalse(self.order.payment_ids)
        self.assertEqual(self.invoice._bsv_page_kind(), "processing")
        self.mc.main.mine()
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.tx.state), ("settled", "done"))
        self.assertEqual(len(self.order.payment_ids), 1)
        self.assertEqual(self.order.payment_ids.online_account_payment_id, self.tx.payment_id)
        self.assertEqual(self.invoice._bsv_page_kind(), "settled")

    def test_a_posted_order_holds_a_bitcoin_sv_payment_with_odoos_reason(self):
        self.order.write({"state": "done"})
        payments = self.order.payment_ids
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        self.assertTrue(self.invoice.pos_closed)
        self.assertEqual((self.invoice.status, self.invoice.held, self.invoice.odoo_target),
                         ("settled", "pos_closed", "pending"))
        self.assertEqual(self.tx.state, "pending")
        self.assertEqual(self.tx.state_message,
                         "Bitcoin SV: You cannot edit a payment for a posted order.")
        self.assertEqual(self.order.payment_ids, payments, "no point of sale payment is added")
        self.assertFalse(self.tx.payment_id)
        self.assertTrue(self.invoice.bsv_can_refund)

    def hold_a_processing_payment(self, close_order):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.tx.state), ("processing", "pending"))
        self.assertEqual(self.tx.state_message,
                         "Bitcoin SV: Your payment has been received and is now processing.")
        close_order()
        self.mc.main.mine()
        self.run_check(60)
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.held, self.invoice.odoo_target),
                         ("settled", "pos_closed", "pending"))
        self.assertEqual(self.tx.state, "pending")
        self.assertEqual(self.tx.state_message,
                         "Bitcoin SV: You cannot edit a payment for a posted order.")

    def test_a_posted_order_replaces_the_mempool_message_of_a_processing_payment(self):
        self.hold_a_processing_payment(lambda: self.order.write({"state": "done"}))

    def test_an_invoiced_order_replaces_the_mempool_message_of_a_processing_payment(self):
        move = self.env["account.move"].create({"move_type": "out_invoice",
                                                "partner_id": self.env.user.partner_id.id})
        self.hold_a_processing_payment(lambda: setattr(self.order, "account_move", move))

    def test_an_invoiced_order_holds_a_bitcoin_sv_payment_too(self):
        move = self.env["account.move"].create({"move_type": "out_invoice",
                                                "partner_id": self.env.user.partner_id.id})
        self.order.account_move = move
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.assertEqual((self.invoice.held, self.invoice.odoo_target), ("pos_closed", "pending"))

    def test_an_order_paid_by_cash_is_not_held(self):
        self.pay_by_cash()
        self.assertFalse(self.invoice._bsv_pos_closed())

    def test_two_attempts_for_one_order_paid_in_one_block_each_add_a_payment(self):
        tx2, invoice2 = self.handed_out(
            amount=self.order.amount_total, currency=self.order.currency_id,
            pos_order_id=self.order.id, landing_route="/pos/pay/confirmation/%s" % self.order.id)
        self.pay_in_full(self.invoice, confirmed=True)
        self.pay_in_full(invoice2, confirmed=True)
        self.run_check()
        pair = self.invoice | invoice2
        self.assertEqual(pair.mapped("odoo_target"), ["done", "done"])
        self.process()
        # A paid order is not yet posted, so Odoo takes both payments.
        self.assertEqual(len(self.order.payment_ids), 2)

    def test_a_draft_order_is_not_closed(self):
        self.assertFalse(self.invoice._bsv_pos_closed())
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.assertEqual((self.invoice.odoo_target, self.invoice.pos_closed), ("done", False))

    def test_mark_settled_is_refused_for_a_posted_order(self):
        self.order.write({"state": "done"})
        with self.assertRaises(UserError) as caught:
            self.invoice._bsv_refuse_closed_pos_order()
        self.assertEqual(caught.exception.args[0],
                         "You cannot edit a payment for a posted order.")

    def test_mark_settled_is_refused_for_an_invoiced_order(self):
        move = self.env["account.move"].create({"move_type": "out_invoice",
                                                "partner_id": self.env.user.partner_id.id})
        self.order.account_move = move
        with self.assertRaises(UserError):
            self.invoice._bsv_refuse_closed_pos_order()

    def test_mark_settled_is_not_refused_for_an_order_paid_by_cash(self):
        self.pay_by_cash()
        self.invoice._bsv_refuse_closed_pos_order()

    def test_an_open_order_is_not_refused(self):
        self.invoice._bsv_refuse_closed_pos_order()

    def test_a_pending_payment_does_not_block_a_second_one_for_the_same_order(self):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        again = self.new_transaction(
            amount=self.order.amount_total, currency=self.order.currency_id,
            pos_order_id=self.order.id)
        self.hand_out(again)
        self.assertTrue(again._bsv_invoice())
