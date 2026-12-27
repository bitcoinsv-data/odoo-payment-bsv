"""Payments around expiry and at the end of the watch, and the notes a merchant gets."""

import importlib.util
import pathlib
from datetime import timedelta
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from ..bsv_core import tx as core_tx
from .mock_chain import make_tx
from .test_lifecycle_flows import ChannelCase, FlowCase

DATA_SERVICES = ("bsva", "bananablocks", "bitails")
HOUR = 3600
DAY = 24 * HOUR
MODULE = pathlib.Path(__file__).resolve().parent.parent


class NotesCase:
    """Reads the notes of the module on documents and on the payment record."""

    def notes_on(self, record):
        return [str(body) for body in record.message_ids.sorted("id").mapped("body")
                if "Bitcoin SV: " in (body or "")]

    def outage(self):
        for service in DATA_SERVICES:
            self.mc.fail(service, "timeout")

    def seconds_to(self, moment):
        return (moment - self.clock).total_seconds()

    def expire(self, invoice):
        """The time runs out with nothing paid, or not enough, and Odoo processes it."""
        self.run_check(self.seconds_to(invoice.expires_at) + 60)
        self.process()
        self.assertEqual(invoice.status, "expired")

    def walk_to(self, moment):
        """Checks every hour until `moment`."""
        while self.seconds_to(moment) > HOUR:
            self.run_check(HOUR)
        self.run_check(self.seconds_to(moment))


@tagged("post_install", "-at_install", "payment_bsv")
class TestPaidInTime(NotesCase, FlowCase):
    """A payment made before expiry counts as in time, whenever the module gets to see it."""

    def assert_in_time(self, invoice):
        self.assertEqual((invoice.status, invoice.exception), ("processing", "none"))
        self.assertTrue(invoice.output_ids.on_time)

    def test_a_payment_ten_seconds_before_expiry_is_in_time(self):
        invoice = self.make_payment()
        self.run_check(14 * 60)
        self.advance(50)
        self.pay(invoice.address, 100000)
        self.run_check(15)
        self.assert_in_time(invoice)

    def test_a_payment_the_services_list_seconds_after_expiry_is_in_time(self):
        """Sent 2 seconds before expiry; the data services list it 4 seconds after expiry."""
        invoice = self.make_payment()
        self.run_check(14 * 60)
        self.run_check(62)
        self.assertEqual(invoice.status, "new")
        self.advance(2)
        self.pay(invoice.address, 100000)
        self.run_check(6)
        self.assert_in_time(invoice)

    def test_a_check_asked_before_expiry_never_ends_the_payment(self):
        """The services are asked 30 seconds before expiry. Another payment takes 40 seconds."""
        slow = self.make_payment()
        invoice = self.make_payment()
        self.pay(slow.address, 100000)
        self.advance(14 * 60 + 30)
        model = type(invoice)
        original = model._bsv_double_spend

        def slow_work(record, chain):
            result = original(record, chain)
            if record.id == slow.id:
                self.advance(20)
                self.pay(invoice.address, 100000)
                self.advance(20)
            return result

        with patch.object(model, "_bsv_double_spend", slow_work):
            self.Invoice._bsv_run()
        self.env.invalidate_all()
        self.assertFalse(invoice.output_ids)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))
        self.run_check(60)
        self.assert_in_time(invoice)

    def test_a_payment_made_while_no_service_answered_is_in_time(self):
        """Paid 5 minutes before expiry. No answer from 7 minutes before to 3 minutes after it."""
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.run_check(8 * 60)
        self.outage()
        self.run_check(2 * 60)
        self.pay(invoice.address, 100000)
        for _minute in range(8):
            self.run_check(60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))
        self.assertTrue(invoice.delayed)
        self.mc.heal()
        self.run_check(60)
        self.assert_in_time(invoice)
        self.process()
        self.assertEqual(self.state(invoice), "pending")
        self.assertFalse([note for note in self.notes_on(move) if "xpir" in note])

    def test_a_payment_made_while_the_scheduled_check_was_stopped_is_in_time(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.run_check(60)
        self.pay(invoice.address, 100000, confirmed=True)
        self.mc.main.mine(blocks=100)
        self.run_check(26 * HOUR)
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("settled", "none"))
        self.assertEqual(self.state(invoice), "done")
        self.assertFalse(self.notes_on(move))

    def paid_before_the_check_stopped(self, stopped=26 * HOUR, speed="1", confirmed=True):
        """Paid in time and in a block. The scheduled check stops one minute after the start."""
        invoice = self.make_payment(speed=speed)
        self.run_check(60)
        paid = self.pay(invoice.address, 100000, confirmed=confirmed)
        self.mc.main.mine(blocks=100)
        self.advance(stopped)
        return invoice, paid

    def assert_settles(self, invoice, checks=2):
        for _check in range(checks):
            self.run_check(600)
        self.process()
        self.assertEqual((invoice.status, invoice.exception, self.state(invoice)),
                         ("settled", "none", "done"))

    def test_a_transaction_that_cannot_be_read_after_a_day_without_checks_is_waited_for(self):
        invoice, _paid = self.paid_before_the_check_stopped()
        with patch.object(type(self.env["payment.bsv.service"]), "_raw_tx", lambda *args: None):
            self.run_check(60)
        self.assertFalse(invoice.output_ids)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))
        self.assert_settles(invoice)

    def test_a_transaction_nobody_can_read_after_a_day_without_checks_is_named_in_a_note(self):
        invoice, paid = self.paid_before_the_check_stopped()
        with patch.object(type(self.env["payment.bsv.service"]), "_raw_tx", lambda *args: None):
            self.run_check(60)
            self.walk_to(self.clock + timedelta(hours=23))
            self.assertEqual(invoice.status, "new")
            self.assertFalse(self.notes_on(invoice))
            self.walk_to(self.clock + timedelta(hours=2))
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))
        self.assertEqual(len([note for note in self.notes_on(invoice) if paid.txid in note]), 1)

    def test_a_decision_made_while_the_check_asks_the_services_is_kept(self):
        """The merchant closes the payment after the check chose it and before the check locks it."""
        invoice = self.make_payment()
        model = type(invoice)
        original = model._bsv_read_history

        def slow_answers(records, network, invoices):
            answers = original(records, network, invoices)
            self.assertEqual(invoices.mapped("status"), ["new"])
            self.env.cr.execute(
                "UPDATE payment_bsv_invoice SET status = 'invalid', exception = 'marked', "
                "odoo_target = 'error', accepted_at = %s WHERE id = %s", (self.clock, invoice.id))
            return answers

        with patch.object(model, "_bsv_read_history", slow_answers):
            self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("invalid", "marked", "error"))

    def test_a_payment_one_service_lists_after_a_day_without_checks_is_waited_for(self):
        invoice, _paid = self.paid_before_the_check_stopped()
        for service in ("bananablocks", "bitails"):
            self.mc.fail(service, "timeout")
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))
        self.mc.heal()
        self.assert_settles(invoice)

    def test_a_payment_found_after_a_day_without_checks_gets_the_whole_monitoring_time(self):
        """It is not in a block yet when the checks start again."""
        invoice = self.make_payment()
        self.run_check(60)
        self.advance(26 * HOUR)
        self.pay(invoice.address, 100000)
        self.run_check(60)
        self.assert_in_time(invoice)
        self.walk_to(self.clock + timedelta(hours=20))
        self.assertEqual(invoice.status, "processing")
        self.walk_to(self.clock + timedelta(hours=5))
        self.assertEqual(invoice.status, "invalid")

    def test_a_confirmed_payment_is_not_invalid_while_the_chain_height_is_unknown(self):
        """It has 100 confirmations after nine days without checks. The first check cannot read the
        height of the chain."""
        for speed in ("1", "6"):
            invoice, _paid = self.paid_before_the_check_stopped(stopped=9 * DAY, speed=speed)
            with patch.object(type(self.chain_row("main")), "_read_tips", lambda *a, **k: {}):
                self.run_check(60)
            self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"), speed)
            self.mc.heal()
            self.assert_settles(invoice)

    def test_a_confirmed_payment_is_not_invalid_while_its_proof_cannot_be_read(self):
        invoice, _paid = self.paid_before_the_check_stopped(stopped=9 * DAY)
        for service in DATA_SERVICES:
            self.mc.fail(service, "timeout", only="/proof")
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"))
        self.mc.heal()
        self.assert_settles(invoice)

    def test_a_part_payment_is_waited_for_while_its_block_proof_cannot_be_read(self):
        """Two parts made in time. One data service does not answer, so both count in their block."""
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.pay(invoice.address, 60000)
        second = self.pay(invoice.address, 40000)
        self.run_check(60)
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))
        self.mc.main.mine()
        model = type(self.chain_row("main"))
        original = model._prove
        with patch.object(model, "_prove", lambda chain, txid: (
                None if txid == second.txid else original(chain, txid))):
            self.run_check(600)
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 60000))
        self.assert_settles(invoice)

    def test_a_payment_with_the_newest_block_as_its_lock_time_is_waited_for(self):
        """A wallet can write the height of the newest block into the transaction. One data service
        does not answer, and another one is asked for that height only every 10 minutes."""
        invoice = self.make_payment()
        self.run_check(605)
        self.mc.fail("bananablocks", "timeout")
        self.mc.main.mine()
        self.pay(invoice.address, 100000, locktime=self.mc.main.tip.height, sequence=0xFFFFFFFE)
        self.run_check(60)
        self.run_check(self.seconds_to(invoice.expires_at) + 11)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))
        self.mc.main.mine()
        self.assert_settles(invoice)

    def test_a_double_spend_seen_at_expiry_leaves_time_for_the_first_answer(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 60000)
        second = self.pay(invoice.address, 40000)
        self.run_check(60)
        self.assertEqual(invoice.status, "processing")
        self.advance(self.seconds_to(invoice.expires_at) + 2)
        invoice.output_ids.filtered(lambda o: o.txid == second.txid).write(
            {"double_spend_state": "conflict", "double_spend_asked_at": self.clock})
        invoice.next_check_at = self.clock
        self.run_check(0)
        self.assertEqual((invoice.status, invoice.exception), ("new", "paid_partial"))
        self.pay(invoice.address, 40000)
        self.run_check(9)
        self.assertEqual((invoice.status, invoice.exception), ("processing", "none"))

    def test_a_payment_confirmed_just_before_the_end_is_not_invalid_while_a_service_is_behind(self):
        """One data service does not answer. Another one is asked for the chain height only every 10
        minutes, so the two services that must agree on the height do not name the new block yet."""
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check(60)
        self.walk_to(invoice.monitoring_ends_at - timedelta(minutes=20))
        self.run_check(14 * 60)
        self.assertEqual(invoice.status, "processing")
        self.mc.fail("bananablocks", "timeout")
        self.mc.main.mine()
        self.run_check(self.seconds_to(invoice.monitoring_ends_at))
        self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"))
        self.assert_settles(invoice)

    def test_a_part_payment_that_drops_out_for_a_moment_around_expiry_stays_in_time(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 60000)
        second = self.pay(invoice.address, 40000)
        self.run_check(14 * 60)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mempool.remove(second.txid)
        for _check in range(3):
            self.run_check(120)
        self.assertGreater(self.clock, invoice.expires_at)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.add_to_mempool(second)
        self.mc.main.mine()
        self.assert_settles(invoice)

    def drops_out_over_expiry(self, invoice, tx, minutes=30):
        """Every service stops listing `tx` one minute before expiry and lists it again later."""
        self.run_check(13 * 60)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mempool.remove(tx.txid)
        for _minute in range(minutes):
            self.run_check(60)
        self.assertGreater(self.clock, invoice.expires_at)

    def test_a_payment_that_drops_out_for_half_an_hour_over_expiry_stays_in_time(self):
        for amounts in ((100000,), (60000, 40000)):
            move = self.make_customer_invoice()
            invoice = self.make_payment(invoices=move)
            for sats in amounts:
                last = self.pay(invoice.address, sats)
            self.drops_out_over_expiry(invoice, last)
            self.assertTrue(invoice.output_ids.filtered("gone"))
            self.assertEqual((invoice.status, invoice.odoo_target), ("new", "pending"), amounts)
            self.assertTrue(invoice.delayed)
            self.mc.main.add_to_mempool(last)
            self.mc.main.mine()
            self.assert_settles(invoice)
            self.assertEqual(self.notes_on(move), [
                "<p>Bitcoin SV: Your payment has been received and is now processing.</p>"])

    def test_a_payment_that_never_comes_back_expires_after_the_monitoring_time(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 60000)
        lost = self.pay(invoice.address, 40000)
        self.drops_out_over_expiry(invoice, lost)
        self.walk_to(invoice.monitoring_ends_at - timedelta(hours=1))
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "pending"))
        self.walk_to(invoice.monitoring_ends_at + timedelta(minutes=10))
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "paid_partial", "cancel"))

    def test_a_part_payment_that_drops_out_does_not_hold_back_the_expiry(self):
        """It would not be enough when it came back."""
        invoice = self.make_payment()
        lost = self.pay(invoice.address, 60000)
        self.run_check(60)
        self.mc.main.mempool.remove(lost.txid)
        for _minute in range(15):
            self.run_check(60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))

    def test_a_payment_after_the_first_answer_since_expiry_is_late(self):
        invoice = self.make_payment()
        self.expire(invoice)
        self.pay(invoice.address, 100000)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertFalse(invoice.output_ids.on_time)

    def test_one_answering_service_is_enough_to_end_a_payment_nobody_paid(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))

    def test_a_mined_payment_is_not_called_unconfirmed_while_its_block_is_unknown(self):
        """The services stop answering before the block and come back after the monitoring time."""
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.process()
        self.assertEqual(invoice.status, "processing")
        self.outage()
        self.mc.main.mine()
        self.run_check(DAY + HOUR)
        self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"))
        self.assertTrue(invoice.watching)
        self.mc.heal()
        self.run_check(600)
        self.process()
        self.assertEqual((invoice.status, self.state(invoice)), ("settled", "done"))

    def test_a_block_without_a_proof_is_waited_for_one_week(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.pay(invoice.address, 100000)
        self.run_check()
        for service in DATA_SERVICES:
            self.mc.fail(service, "timeout", only="/proof")
        self.mc.main.mine()
        self.walk_to(invoice.monitoring_ends_at)
        self.assertEqual((invoice.status, invoice.output_ids.confirmations), ("processing", 0))
        self.run_check(8 * DAY)
        self.process()
        self.assertEqual((invoice.status, self.state(invoice)), ("invalid", "error"))
        self.assertIn("Invoice has payments that failed to confirm on time", str(self.notes_on(move)))


@tagged("post_install", "-at_install", "payment_bsv")
class TestEndOfWatch(NotesCase, FlowCase):
    """The watch ends with a check that got every answer, never by the clock alone."""

    def test_the_watch_ends_at_the_first_complete_check_after_the_monitoring_time(self):
        invoice = self.make_payment()
        self.expire(invoice)
        self.walk_to(invoice.monitoring_ends_at)
        self.assertFalse(invoice.watching)

    def test_a_payment_made_before_a_day_without_answers_is_found(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.run_check(60)
        self.outage()
        self.pay(invoice.address, 100000)
        for _hour in range(25):
            self.run_check(HOUR)
        self.assertEqual(invoice.status, "new")
        self.assertTrue(invoice.watching)
        self.mc.main.mine()
        self.mc.heal()
        self.run_check(600)
        self.process()
        self.assertEqual((invoice.status, self.state(invoice)), ("settled", "done"))

    def test_a_late_payment_during_an_outage_over_the_end_of_the_watch_is_noted(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.expire(invoice)
        self.walk_to(invoice.monitoring_ends_at - timedelta(minutes=60))
        self.outage()
        self.pay(invoice.address, 100000)
        self.run_check(HOUR)
        self.run_check(HOUR)
        self.assertTrue(invoice.watching)
        self.mc.main.mine()
        self.mc.heal()
        self.run_check(600)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertIn("Invoice was paid after expiration", str(self.notes_on(move)))
        self.run_check(600)
        self.assertFalse(invoice.watching)

    def test_one_service_down_at_the_last_check_does_not_end_the_watch(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.expire(invoice)
        self.walk_to(invoice.monitoring_ends_at - timedelta(minutes=5))
        self.mc.fail("bananablocks", "timeout")
        self.pay(invoice.address, 100000)
        for _minute in range(6):
            self.run_check(60)
        self.assertTrue(invoice.watching)
        self.assertFalse(invoice.output_ids.counted)
        self.mc.heal()
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertIn("Invoice was paid after expiration", str(self.notes_on(move)))

    def test_the_watch_ends_a_week_later_when_one_service_never_comes_back(self):
        invoice = self.make_payment()
        self.expire(invoice)
        self.mc.fail("bananablocks", "timeout")
        self.walk_to(invoice.monitoring_ends_at)
        self.assertTrue(invoice.watching)
        self.run_check(6 * DAY)
        self.assertTrue(invoice.watching)
        self.run_check(DAY)
        self.assertFalse(invoice.watching)

    def test_the_watch_does_not_end_while_no_service_answers(self):
        invoice = self.make_payment()
        self.expire(invoice)
        self.outage()
        self.run_check(30 * DAY)
        self.assertTrue(invoice.watching)
        self.mc.heal()
        self.run_check(600)
        self.assertFalse(invoice.watching)

    def test_a_note_that_fails_in_the_last_check_is_written_by_the_next_one(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.expire(invoice)
        self.pay(invoice.address, 100000, confirmed=True)
        with patch.object(type(invoice), "_bsv_note_key", side_effect=RuntimeError("stopped")), \
                mute_logger("odoo.addons.payment_bsv.models.payment_bsv_check"):
            self.run_check(DAY)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertTrue(invoice.watching)
        self.run_check(60)
        self.assertIn("Invoice was paid after expiration", str(self.notes_on(move)))
        self.assertFalse(invoice.watching)


@tagged("post_install", "-at_install", "payment_bsv")
class TestMoreMoney(NotesCase, ChannelCase):
    """Money that arrives after a payment was closed gets a note of its own."""

    def setUp(self):
        super().setUp()
        self.require_field("payment.transaction", "sale_order_ids", "sale")
        self.order = self.make_sale_order()
        self.tx, self.invoice = self.order_payment(self.order)
        self.total = int(self.invoice.expected_sats)

    def received_note(self, paid, sats, total, confirmed=False):
        coins = self.invoice._bsv_coin_text
        if confirmed:
            return "<p>Bitcoin SV: The transaction %s of %s has been confirmed. Total paid: %s.</p>" % (
                paid.txid, coins(sats), coins(total))
        return ("<p>Bitcoin SV: A payment of %s was detected. Transaction ID: %s. "
                "Total paid: %s.</p>" % (coins(sats), paid.txid, coins(total)))

    def decide(self, decision):
        manager = new_test_user(
            self.env, login="bsv_notes_%s" % decision,
            groups="base.group_user,account.group_account_manager")
        self.invoice.with_user(manager)._bsv_decide(decision)
        self.env.invalidate_all()
        self.process()

    def assert_one_new_note(self, before, note):
        """One note more, with the amount and the transaction; the next checks add nothing."""
        self.process()
        self.assertEqual(self.notes_on(self.order), before + [note])
        self.assertTrue(self.invoice.unusual)
        for _check in range(3):
            self.run_check(600)
        self.assertEqual(self.notes_on(self.order), before + [note])

    def test_more_money_on_an_expired_part_payment(self):
        part = self.total // 4
        self.pay(self.invoice.address, part)
        self.run_check()
        self.order._action_cancel()
        self.expire(self.invoice)
        before = self.notes_on(self.order)
        self.assertIn("Invoice expired with partial payments", str(before))
        paid = self.pay(self.invoice.address, part)
        self.run_check(60)
        self.assertEqual((self.invoice.status, self.invoice.exception), ("expired", "paid_partial"))
        self.assert_one_new_note(before, self.received_note(paid, part, 2 * part))

    def failing_note(self):
        """The next note of a check cannot be written."""
        return patch.object(type(self.invoice), "_bsv_note_key", side_effect=RuntimeError("stopped"))

    def test_money_that_arrives_before_a_failed_note_is_written_again(self):
        part = self.total // 4
        self.pay(self.invoice.address, part)
        self.run_check()
        with self.failing_note(), mute_logger("odoo.addons.payment_bsv.models.payment_bsv_check"):
            self.expire(self.invoice)
        before = self.notes_on(self.order)
        paid = self.pay(self.invoice.address, part)
        self.run_check(60)
        self.assertEqual((self.invoice.status, self.invoice.exception), ("expired", "paid_partial"))
        self.assertEqual(self.notes_on(self.order), before + [
            "<p>Bitcoin SV: Invoice expired with partial payments</p>",
            self.received_note(paid, part, 2 * part)])

    def test_a_confirmation_before_a_failed_note_is_written_again(self):
        paid = self.pay_in_full(self.invoice)
        self.run_check()
        self.walk_to(self.invoice.monitoring_ends_at - timedelta(seconds=60))
        with self.failing_note(), mute_logger("odoo.addons.payment_bsv.models.payment_bsv_check"):
            self.run_check(61)
        self.process()
        self.assertEqual(self.invoice.status, "invalid")
        before = self.notes_on(self.order)
        self.mc.main.mine()
        self.run_check(600)
        self.assertEqual(self.notes_on(self.order), before + [
            "<p>Bitcoin SV: Invoice has payments that failed to confirm on time</p>",
            self.received_note(paid, self.total, self.total, confirmed=True)])

    def test_a_failed_note_does_not_name_the_payment_that_settled(self):
        self.pay_in_full(self.invoice, confirmed=True)
        with self.failing_note(), mute_logger("odoo.addons.payment_bsv.models.payment_bsv_check"):
            self.run_check()
        self.process()
        self.assertEqual(self.invoice.status, "settled")
        before = self.notes_on(self.order)
        self.run_check(600)
        self.assertEqual(self.invoice.note_key, "settled/none")
        self.assertEqual(self.notes_on(self.order), before)

    def test_a_second_payment_to_a_settled_payment(self):
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual((self.tx.state, self.order.state), ("done", "sale"))
        self.assertFalse(self.invoice.unusual)
        before = self.notes_on(self.order)
        paid = self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(600)
        self.assertEqual((self.invoice.status, self.invoice.exception), ("settled", "none"))
        self.assert_one_new_note(before, self.received_note(paid, self.total, 2 * self.total))
        # The extra money can still be sent back.
        self.assertEqual(self.env["payment.bsv.refund"]._bsv_extra_after_settled(self.invoice), self.total)

    def test_two_payments_in_one_check_get_a_note_each(self):
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        before = self.notes_on(self.order)
        paid = [self.pay(self.invoice.address, sats, confirmed=True) for sats in (1000, 2000)]
        self.run_check(600)
        self.assertCountEqual(self.notes_on(self.order)[len(before):], [
            self.received_note(tx, sats, self.total + 3000)
            for tx, sats in zip(paid, (1000, 2000), strict=True)])

    def test_the_same_amount_again_after_a_late_payment(self):
        self.expire(self.invoice)
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(60)
        self.process()
        before = self.notes_on(self.order)
        self.assertIn("Invoice was paid after expiration", str(before))
        paid = self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(60)
        self.assert_one_new_note(before, self.received_note(paid, self.total, 2 * self.total))

    def test_a_payment_after_mark_as_invalid(self):
        self.decide("invalid")
        before = self.notes_on(self.order)
        paid = self.pay_in_full(self.invoice)
        self.run_check(600)
        # A payment that is Invalid already is told once it is confirmed.
        self.assertEqual(self.notes_on(self.order), before)
        self.mc.main.mine()
        self.run_check(600)
        self.assert_one_new_note(before, self.received_note(paid, self.total, self.total, True))

    def test_a_payment_after_mark_as_settled(self):
        self.decide("settle")
        before = self.notes_on(self.order)
        paid = self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(600)
        self.assert_one_new_note(before, self.received_note(paid, self.total, self.total))

    def test_money_that_was_there_when_the_merchant_decided_gets_no_note(self):
        self.pay_in_full(self.invoice)
        self.run_check()
        self.process()
        before = self.notes_on(self.order)
        self.decide("settle")
        self.mc.main.mine()
        self.run_check(600)
        self.run_check(600)
        self.assertFalse([note for note in self.notes_on(self.order)[len(before):]
                          if "A payment of" in note])

    def test_an_invalid_payment_that_confirms_later(self):
        paid = self.pay_in_full(self.invoice)
        self.run_check()
        self.run_check(DAY + HOUR)
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.settled_sats), ("invalid", 0))
        before = self.notes_on(self.order)
        self.assertIn("Invoice has payments that failed to confirm on time", str(before))
        self.mc.main.mine()
        self.run_check(600)
        self.assertEqual(self.invoice.settled_sats, self.total)
        self.assert_one_new_note(before, self.received_note(paid, self.total, self.total, True))
        self.assertFalse(self.invoice.watching)

    def test_a_dropped_payment_that_returns_after_the_order_was_marked_settled(self):
        paid = self.pay_in_full(self.invoice)
        self.run_check()
        self.mc.main.mempool.remove(paid.txid)
        self.run_check(60)
        self.run_check(11 * 60)
        self.assertTrue(self.invoice.output_ids.gone)
        self.decide("settle")
        before = self.notes_on(self.order)
        self.mc.main.add_to_mempool(paid)
        self.run_check(60)
        self.assert_one_new_note(before, self.received_note(paid, self.total, self.total))


@tagged("post_install", "-at_install", "payment_bsv")
class TestNotesWithoutAnOrder(NotesCase, ChannelCase):
    """With no document left the note goes on the payment record."""

    LATE = "<p>Bitcoin SV: Invoice was paid after expiration</p>"

    def pay_late(self, invoice, factor=1):
        self.pay_in_full(invoice, confirmed=True, factor=factor)
        self.run_check(60)
        self.process()

    def test_a_late_payment_without_any_document(self):
        _tx, invoice = self.handed_out()
        self.expire(invoice)
        self.pay_late(invoice)
        self.assertEqual(self.notes_on(invoice).count(self.LATE), 1)

    def test_a_late_payment_for_a_deleted_order(self):
        self.require_field("payment.transaction", "sale_order_ids", "sale")
        order = self.make_sale_order()
        _tx, invoice = self.order_payment(order)
        self.expire(invoice)
        self.assertFalse(self.notes_on(invoice))
        order._action_cancel()
        order.unlink()
        self.pay_late(invoice)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        self.assertEqual(self.notes_on(invoice), [self.LATE])

    def test_a_part_payment_for_a_deleted_customer_invoice(self):
        move, _tx, invoice = self.customer_invoice_payment()
        self.pay_in_full(invoice, factor=0.5)
        self.run_check()
        move.button_draft()
        move.unlink()
        self.expire(invoice)
        self.assertEqual(self.notes_on(invoice),
                         ["<p>Bitcoin SV: Invoice expired with partial payments</p>"])

    def test_the_order_keeps_the_note_when_there_is_one(self):
        move, _tx, invoice = self.customer_invoice_payment()
        self.expire(invoice)
        self.pay_late(invoice)
        self.assertEqual(self.notes_on(move).count(self.LATE), 1)
        self.assertFalse(self.notes_on(invoice))


@tagged("post_install", "-at_install", "payment_bsv")
class TestPosNotes(NotesCase, ChannelCase):
    """Notes on a point of sale order."""

    def setUp(self):
        super().setUp()
        self.require_field("payment.transaction", "pos_order_id", "pos_online_payment")
        config = self.env["pos.config"].create({"name": "Bitcoin SV shop"})
        session = self.env["pos.session"].create({
            "config_id": config.id, "user_id": self.env.user.id})
        product = self.env["product.product"].create({
            "name": "Coffee", "list_price": 10.0, "available_in_pos": True})
        self.order = self.env["pos.order"].create({
            "session_id": session.id,
            "lines": [Command.create({
                "name": "Coffee", "product_id": product.id, "price_unit": 10.0, "qty": 1.0,
                "discount": 0, "price_subtotal": 10.0, "price_subtotal_incl": 10.0})],
            "amount_total": 10.0, "amount_tax": 0.0, "amount_paid": 0.0, "amount_return": 0.0,
        })
        self.tx, self.invoice = self.handed_out(
            amount=10.0, currency=self.order.currency_id, pos_order_id=self.order.id,
            landing_route="/pos/pay/confirmation/%s" % self.order.id)

    def test_a_late_payment(self):
        self.expire(self.invoice)
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(60)
        self.process()
        self.assertEqual(self.notes_on(self.order)[-1],
                         "<p>Bitcoin SV: Invoice was paid after expiration</p>")
        self.assertFalse(self.notes_on(self.invoice))

    def test_a_payment_for_an_order_that_was_posted_meanwhile(self):
        self.order.write({"state": "done"})
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual((self.invoice.status, self.invoice.held), ("settled", "pos_closed"))
        self.assertTrue(self.invoice.unusual)
        self.assertEqual(self.notes_on(self.order), [
            "<p>Bitcoin SV: The payment was received, but Odoo could not record it. "
            "You cannot edit a payment for a posted order.</p>"])

    def test_an_order_posted_before_odoo_registered_the_payment(self):
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check()
        self.assertEqual((self.invoice.odoo_target, self.invoice.held), ("done", "none"))
        self.order.write({"state": "done"})
        # What Odoo's processing job does: the transaction is done, then the point of sale refuses
        # the payment line, and Odoo tries that again for a day.
        row = self.env["payment.data"].search([("transaction_id", "=", self.tx.id)])
        self.tx.with_context(payment_safe_write=True)._process(row.payload)
        row.unlink()
        self.assertEqual(self.tx.state, "done")
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.tx.with_context(payment_safe_write=True)._post_process()
        self.assertFalse(self.tx.is_post_processed)
        for _check in range(3):
            self.run_check(600)
        self.assertEqual(self.notes_on(self.order), [
            "<p>Bitcoin SV: The payment was received, but Odoo could not record it.</p>"])
        self.assertTrue(self.invoice.unusual)


@tagged("post_install", "-at_install", "payment_bsv")
class TestDeletedTransaction(NotesCase, ChannelCase):
    """A transaction whose address can still receive money cannot be deleted."""

    def setUp(self):
        super().setUp()
        self.tx, self.invoice = self.handed_out()
        self.admin = new_test_user(
            self.env, login="bsv_notes_admin", groups="base.group_user,base.group_system")

    def assert_refused(self):
        with self.assertRaises(UserError) as caught:
            self.tx.with_user(self.admin).unlink()
        self.assertEqual(
            caught.exception.args[0],
            "You cannot delete this transaction, as its Bitcoin SV address has received a payment "
            "or is still monitored for payments.")
        self.env.invalidate_all()
        self.assertTrue(self.invoice.exists())

    def test_while_the_address_is_checked(self):
        self.assert_refused()
        self.expire(self.invoice)
        self.assert_refused()

    def test_after_money_arrived(self):
        self.expire(self.invoice)
        self.pay_in_full(self.invoice, confirmed=True)
        self.run_check(60)
        self.process()
        self.walk_to(self.invoice.monitoring_ends_at)
        self.assertFalse(self.invoice.watching)
        self.assert_refused()

    def test_one_that_received_nothing_can_be_deleted_after_the_watch(self):
        self.expire(self.invoice)
        self.walk_to(self.invoice.monitoring_ends_at)
        self.assertFalse(self.invoice.watching)
        self.tx.with_user(self.admin).unlink()
        self.assertFalse(self.invoice.exists())


@tagged("post_install", "-at_install", "payment_bsv")
class TestUncheckedMoney(NotesCase, FlowCase):
    """Money the module sees and cannot count is named in a note."""

    def unchecked(self, txid):
        return ("<p>Bitcoin SV: The transaction %s could not be verified. Please check the payment "
                "manually.</p>" % txid)

    def test_a_transaction_that_is_too_large(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        big = make_tx([(b"\x6a" + b"\x00" * core_tx.MAX_RAW_BYTES, 0), (invoice.address, 100000)])
        self.mc.main.add_to_mempool(big)
        with mute_logger("odoo.addons.payment_bsv.models.payment_bsv_notify"):
            self.run_check(60)
            self.run_check(60)
        self.assertEqual(self.notes_on(move), [self.unchecked(big.txid)])
        self.assertTrue(invoice.unusual)

    def test_a_transaction_only_one_service_ever_lists(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.expire(invoice)
        self.mc.fail("bananablocks", "timeout")
        paid = self.pay(invoice.address, 100000)
        self.run_check(60)
        self.walk_to(invoice.monitoring_ends_at)
        self.assertFalse(invoice.received_sats)
        self.assertEqual(self.notes_on(move)[-1], self.unchecked(paid.txid))
        self.assertTrue(invoice.unusual)
        # The service is back: the payment counts and gets its note.
        self.mc.heal()
        self.run_check(600)
        self.assertEqual(self.notes_on(move)[-1],
                         "<p>Bitcoin SV: Invoice was paid after expiration</p>")
        self.run_check(600)
        self.assertEqual(len([n for n in self.notes_on(move) if "could not be verified" in n]), 1)

    def test_a_transaction_no_service_can_deliver(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.expire(invoice)
        paid = self.pay(invoice.address, 100000)
        with patch.object(type(self.Service), "_raw_tx", lambda *args, **kwargs: None):
            self.run_check(60)
            self.walk_to(invoice.monitoring_ends_at)
        self.assertTrue(invoice.watching)
        self.assertEqual(self.notes_on(move)[-1], self.unchecked(paid.txid))

    def test_more_payments_than_the_module_counts(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        with patch("odoo.addons.payment_bsv.models.payment_bsv_check.MAX_OUTPUTS", 2), \
                mute_logger("odoo.addons.payment_bsv.models.payment_bsv_notify"):
            for _payment in range(3):
                self.pay(invoice.address, 1000)
            self.run_check(60)
            self.run_check(60)
        self.assertEqual(self.notes_on(move), [
            "<p>Bitcoin SV: Address %s has more than 50 payments, only the first 50 will be "
            "counted.</p>" % invoice.address])


@tagged("post_install", "-at_install", "payment_bsv")
class TestNotRegistered(NotesCase, FlowCase):
    """Odoo's own processing fails."""

    LOGGERS = ("odoo.addons.payment_bsv.models.payment_transaction",
               "odoo.addons.payment.models.payment_data")

    def settled(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        return move, invoice

    def test_a_payment_odoo_could_not_process_is_given_to_odoo_again(self):
        move, invoice = self.settled()
        tx = invoice.transaction_id
        with patch.object(type(tx), "_set_done", side_effect=RuntimeError("one failure")), \
                mute_logger(*self.LOGGERS):
            self.process()
        self.assertEqual(tx.state, "draft")
        self.run_check(600)
        self.process()
        self.assertEqual(tx.state, "done")
        self.assertFalse(self.notes_on(move))

    def test_a_payment_odoo_never_processes_gets_one_note(self):
        move, invoice = self.settled()
        tx = invoice.transaction_id
        with patch.object(type(tx), "_set_done", side_effect=RuntimeError("no way")), \
                mute_logger(*self.LOGGERS):
            for _check in range(8):
                self.process()
                self.run_check(600)
        self.assertEqual(self.notes_on(move), [
            "<p>Bitcoin SV: The payment was received, but Odoo could not record it.</p>"])
        self.assertTrue(invoice.unusual)
        rows = self.env["payment.data"].search_count([("transaction_id", "=", tx.id)])
        self.assertLess(rows, 6)

    def assert_given_to_odoo_again(self, invoice, method, state, action=None):
        """Odoo fails once, the next check gives the payment to Odoo again, and then never more."""
        tx = invoice.transaction_id
        with patch.object(type(tx), method, side_effect=RuntimeError("one failure")), \
                mute_logger(*self.LOGGERS):
            if action:
                action()
            self.process()
        self.assertNotEqual(tx.state, state)
        self.run_check(600)
        self.process()
        self.assertEqual(tx.state, state)
        given = invoice.odoo_target_seq
        for _check in range(3):
            self.run_check(600)
            self.process()
        self.assertEqual((tx.state, invoice.odoo_target_seq), (state, given))

    def test_every_other_status_is_given_to_odoo_again(self):
        manager = new_test_user(
            self.env, login="bsv_again", groups="base.group_user,account.group_account_manager")
        with self.subTest("Processing"):
            invoice = self.make_payment(invoices=self.make_customer_invoice(), speed="6")
            self.pay(invoice.address, 100000)
            self.run_check()
            self.assert_given_to_odoo_again(invoice, "_set_pending", "pending")
        with self.subTest("Invalid"):
            self.assert_given_to_odoo_again(
                invoice, "_set_error", "error",
                action=lambda: invoice.with_user(manager)._bsv_decide("invalid"))
        with self.subTest("Expired"):
            invoice = self.make_payment(invoices=self.make_customer_invoice())
            self.run_check(self.seconds_to(invoice.expires_at) + 60)
            self.assert_given_to_odoo_again(invoice, "_set_canceled", "cancel")

    def test_failures_of_an_earlier_status_do_not_use_up_the_tries_of_a_settled_payment(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        tx = invoice.transaction_id
        self.pay(invoice.address, 100000)
        with patch.object(type(tx), "_set_pending", side_effect=RuntimeError("no way")), \
                mute_logger(*self.LOGGERS):
            for _check in range(6):
                self.run_check(600)
                self.process()
        self.mc.main.mine()
        self.run_check(600)
        with patch.object(type(tx), "_set_done", side_effect=RuntimeError("one failure")), \
                mute_logger(*self.LOGGERS):
            self.process()
        self.run_check(600)
        self.process()
        self.assertEqual(tx.state, "done")
        self.assertFalse([note for note in self.notes_on(move) if "could not record" in note])

    def found_after_two_days(self):
        """The scheduled check was stopped, so monitoring is over when the payment is found."""
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.pay(invoice.address, 100000, confirmed=True)
        self.mc.main.mine(blocks=100)
        self.run_check(48 * HOUR)
        self.assertEqual(invoice.status, "settled")
        return move, invoice

    def test_monitoring_goes_on_until_odoo_has_recorded_the_payment(self):
        move, invoice = self.found_after_two_days()
        tx = invoice.transaction_id
        with patch.object(type(tx), "_set_done", side_effect=RuntimeError("one failure")), \
                mute_logger(*self.LOGGERS):
            self.process()
        self.run_check(600)
        self.process()
        self.assertEqual((tx.state, tx.is_post_processed), ("done", True))
        self.run_check(600)
        self.assertFalse(invoice.watching)
        self.assertFalse(self.notes_on(move))

    def test_a_payment_odoo_never_processes_after_monitoring_gets_one_note(self):
        move, invoice = self.found_after_two_days()
        with patch.object(type(invoice.transaction_id), "_set_done", side_effect=RuntimeError("no way")), \
                mute_logger(*self.LOGGERS):
            for _check in range(8):
                self.process()
                self.run_check(600)
        self.assertEqual(self.notes_on(move), [
            "<p>Bitcoin SV: The payment was received, but Odoo could not record it.</p>"])
        self.assertFalse(invoice.watching)

    def test_a_done_transaction_odoo_cannot_book_gets_one_note(self):
        """Odoo tries to book the payment for a day and then leaves it."""
        for made in (self.settled, self.found_after_two_days):
            with self.subTest(made.__name__):
                move, invoice = made()
                tx = invoice.transaction_id
                # Odoo rolls its attempt back and goes on: the transaction is done and not recorded.
                with patch.object(
                        type(self.env["payment.data"]), "_post_process_transaction", return_value=1.0):
                    self.process()
                self.assertEqual((tx.state, tx.is_post_processed), ("done", False))
                self.run_check(600)
                self.assertFalse(self.notes_on(move))
                for _check in range(4):
                    self.run_check(9 * HOUR)
                self.assertEqual(self.notes_on(move), [
                    "<p>Bitcoin SV: The payment was received, but Odoo could not record it.</p>"])
                self.assertTrue(invoice.unusual)
                self.mc.main.mine(blocks=10)
                self.run_check(24 * HOUR)
                self.assertFalse(invoice.watching)


@tagged("post_install", "-at_install", "payment_bsv")
class TestUpgrade(NotesCase, FlowCase):
    """The step that updates the payments of version 20.0.1.0.0."""

    def migrate(self):
        path = MODULE / "migrations" / "20.0.1.0.1" / "post-migrate.py"
        spec = importlib.util.spec_from_file_location("payment_bsv_post_migrate", path)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        self.env.flush_all()
        script.migrate(self.env.cr, "20.0.1.0.0")
        self.env.invalidate_all()

    def as_before(self, invoices):
        """The new fields are empty after the update."""
        self.env.flush_all()
        invoices.write({"late_from": False, "noted_txids": False})
        invoices.output_ids.write({"noted": False})

    def test_earlier_payments_get_one_more_check(self):
        move = self.make_customer_invoice()
        settled = self.make_payment(invoices=move)
        self.pay(settled.address, 100000, confirmed=True)
        self.run_check()
        self.process()
        self.pay(settled.address, 5000, confirmed=True)
        missed_move = self.make_customer_invoice()
        missed = self.make_payment(invoices=missed_move)
        self.run_check(600)
        self.expire(missed)
        self.mc.main.mine(blocks=8)
        self.walk_to(missed.monitoring_ends_at)
        self.assertFalse((settled | missed).filtered("watching"))
        self.pay(missed.address, 100000, confirmed=True)
        self.assertEqual(len(self.notes_on(move)), 1)
        self.as_before(settled | missed)
        self.migrate()
        self.assertEqual((settled | missed).mapped("watching"), [True, True])
        self.assertEqual(missed.late_from, missed.expires_at)
        self.run_check(60)
        # Version 20.0.1.0.0 wrote no note for the second payment of a settled one: it comes now.
        self.assertEqual(len(self.notes_on(move)), 2)
        self.assertIn("A payment of 0.00005000 BSV was detected", self.notes_on(move)[1])
        self.assertEqual((missed.status, missed.exception), ("expired", "paid_late"))
        self.assertIn("Invoice was paid after expiration", str(self.notes_on(missed_move)))
        self.run_check(600)
        self.assertFalse((settled | missed).filtered("watching"))

    def test_a_payment_that_was_not_confirmed_before_the_update_gets_its_note_later(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        self.as_before(invoice)
        self.migrate()
        self.walk_to(invoice.monitoring_ends_at)
        self.assertEqual(invoice.status, "invalid")
        self.mc.main.mine()
        self.run_check(600)
        self.assertIn("has been confirmed", str(self.notes_on(move)))

    def test_an_invalid_payment_gets_its_note_at_the_chosen_confirmations(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move, speed="6")
        self.pay(invoice.address, 100000, confirmed=True)
        self.mc.main.mine(blocks=2)
        self.run_check()
        self.walk_to(invoice.monitoring_ends_at)
        self.assertEqual(invoice.status, "invalid")
        self.as_before(invoice)
        self.migrate()
        told = len(self.notes_on(move))
        self.run_check(600)
        self.assertEqual(len(self.notes_on(move)), told)
        self.mc.main.mine(blocks=4)
        self.run_check(600)
        self.assertIn("has been confirmed", self.notes_on(move)[told])

    def test_a_payment_updated_before_expiry_is_judged_by_the_first_answer(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        self.as_before(invoice)
        self.migrate()
        self.assertFalse(invoice.late_from)

    def test_an_address_with_too_many_transactions_gets_its_note(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move)
        self.run_check()
        invoice.delayed_reason = "too many transactions at this address"
        self.as_before(invoice)
        self.migrate()
        with patch.object(type(invoice), "_bsv_listing", self.with_more_pages(invoice)):
            self.run_check(60)
        self.assertEqual(self.notes_on(move), [
            "<p>Bitcoin SV: Address %s has too many transactions. Please check the payment "
            "manually.</p>" % invoice.address])

    def test_the_payments_above_the_limit_are_read_once_more(self):
        move = self.make_customer_invoice()
        invoice = self.make_payment(invoices=move, expected=10 ** 9)
        for _number in range(51):
            self.pay(invoice.address, 1000)
        self.run_check()
        self.run_check(600)
        self.assertEqual(len(invoice.output_ids), 50)
        told = [note for note in self.notes_on(move) if "more than 50" in note]
        self.assertEqual(len(told), 1)
        self.as_before(invoice)
        self.migrate()
        self.run_check(60)
        self.run_check(600)
        self.assertEqual(
            [note for note in self.notes_on(move) if "more than 50" in note], told * 2)

    def with_more_pages(self, invoice):
        original = type(invoice)._bsv_listing

        def listing(record, *args, **kwargs):
            answer = original(record, *args, **kwargs)
            answer.more_pages = True
            return answer
        return listing

    def test_a_new_payment_stays_as_it_is(self):
        invoice = self.make_payment()
        self.run_check()
        self.as_before(invoice)
        self.migrate()
        self.assertFalse(invoice.late_from)
        self.pay(invoice.address, 100000)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("processing", "none"))
