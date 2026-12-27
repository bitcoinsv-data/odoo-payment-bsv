"""The address hand-out: gates, index, history, payment record, triggers, redirect."""

import json
import threading
from time import sleep as real_sleep
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import psycopg2.errors

from odoo import SUPERUSER_ID, api, fields
from odoo.addons.payment import utils as payment_utils
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from ..models.payment_transaction import MAX_ATTEMPTS, NO_ADDRESS_LOG
from ._handout_case import NOT_CREATED, HandoutCase
from .test_key_setup import TPUB3, TXID_A

TX_MODULE = "odoo.addons.payment_bsv.models.payment_transaction"
SERVICE_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_service"
CHECK_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_check"


@tagged("post_install", "-at_install", "payment_bsv")
class TestHandoutRecord(HandoutCase):
    """What a good hand-out leaves behind."""

    def test_the_payment_record_has_every_expected_value(self):
        tx, invoice = self.handed_out()
        expected, threshold = self.expected()
        chain = self.chain_row(self.network)
        self.assertEqual(invoice.transaction_id, tx)
        self.assertEqual((invoice.key_id, invoice.derivation_index), (self.key, 0))
        self.assertEqual(invoice.address, self.key._bsv_address(0))
        self.assertEqual((invoice.network, invoice.is_live), ("test", False))
        self.assertEqual(invoice.currency_id, tx.currency_id)
        self.assertEqual(invoice.fiat_amount, 10.0)
        self.assertEqual(Decimal(invoice.rate), Decimal("54.321"))
        self.assertEqual(invoice.rate_source, "coingecko")
        self.assertEqual(invoice.rate_time, self.clock)
        self.assertEqual((invoice.expected_sats, invoice.threshold_sats), (expected, threshold))
        self.assertEqual(invoice.expected_sats, 18409087.0)
        self.assertEqual(invoice.received_sats, 0)
        self.assertEqual(invoice.speed_policy, "1")
        self.assertEqual(invoice.tolerance, 0)
        self.assertEqual((invoice.invoice_expiration, invoice.monitoring_expiration), (15, 1440))
        self.assertEqual(invoice.created_at, self.clock)
        self.assertEqual(invoice.expires_at, self.clock + timedelta(minutes=15))
        self.assertEqual(invoice.monitoring_ends_at, self.clock + timedelta(minutes=15 + 1440))
        self.assertTrue(chain.agreed_height)
        self.assertEqual((invoice.issued_height, invoice.expiry_height),
                         (chain.agreed_height, chain.agreed_height))
        self.assertEqual((invoice.status, invoice.exception, invoice.held), ("new", "none", "none"))
        self.assertEqual((invoice.odoo_target, invoice.odoo_target_seq), ("draft", 0))
        self.assertEqual(invoice.next_check_at, self.clock)
        self.assertTrue(invoice.watching)
        self.assertEqual(invoice.company_id, tx.company_id)
        self.assertEqual(tx.state, "draft")

    def test_each_hand_out_takes_the_next_index(self):
        _tx1, first = self.handed_out()
        _tx2, second = self.handed_out()
        self.assertEqual((first.derivation_index, second.derivation_index), (0, 1))
        self.assertNotEqual(first.address, second.address)
        self.key.invalidate_recordset()
        self.assertEqual(self.key.next_index, 2)

    def test_the_settings_are_copied_to_the_record(self):
        self.provider.write({
            "bsv_speed_policy": "2", "bsv_invoice_expiration": 30,
            "bsv_monitoring_expiration": 600, "bsv_payment_tolerance": 2.5,
        })
        _tx, invoice = self.handed_out()
        _expected, threshold = self.expected(tolerance="2.5")
        self.assertEqual(invoice.speed_policy, "2")
        self.assertEqual((invoice.invoice_expiration, invoice.monitoring_expiration), (30, 600))
        self.assertEqual(invoice.expires_at, self.clock + timedelta(minutes=30))
        self.assertEqual(invoice.tolerance, 2.5)
        self.assertEqual(invoice.threshold_sats, threshold)
        self.assertLess(invoice.threshold_sats, invoice.expected_sats)
        self.provider.write({"bsv_speed_policy": "6"})
        self.assertEqual(invoice.speed_policy, "2", "later changes do not touch an open payment")

    def test_the_order_is_priced_at_the_rate_of_the_source_with_no_spread(self):
        _tx, invoice = self.handed_out()
        self.assertEqual(Decimal(invoice.rate), Decimal("54.321"))
        self.assertEqual(invoice.expected_sats, self.expected()[0])

    def test_the_rate_is_the_one_of_the_order_currency(self):
        euro = self.env.ref("base.EUR")
        euro.active = True
        _tx, invoice = self.handed_out(currency=euro)
        self.assertEqual(invoice.currency_id, euro)
        self.assertEqual(Decimal(invoice.rate), Decimal("50.00"))
        self.assertEqual(invoice.expected_sats, 20000000)

    def test_bananablocks_prices_the_order_when_coingecko_is_down(self):
        self.mc.fail("coingecko", "timeout")
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.rate_source, "bananablocks")
        self.assertEqual(Decimal(invoice.rate), Decimal("54.30"))

    def test_the_cron_gets_a_trigger_before_and_after_expiry_and_at_monitoring_end(self):
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        before = set(self.env["ir.cron.trigger"].search([("cron_id", "=", cron.id)]).mapped("call_at"))
        _tx, invoice = self.handed_out()
        after = set(self.env["ir.cron.trigger"].search([("cron_id", "=", cron.id)]).mapped("call_at"))
        self.assertEqual(after - before, {
            invoice.expires_at - timedelta(seconds=60), invoice.expires_at + timedelta(seconds=10),
            invoice.monitoring_ends_at})

    def test_the_redirect_values_carry_the_transaction_id_and_a_token_built_with_env(self):
        tx = self.new_transaction(reference="INV/2026/00001-1")
        values = self.hand_out(tx)
        self.assertEqual(values["api_url"], "/payment/bsv/pay/%s" % tx.id)
        self.assertNotIn(tx.reference, values["api_url"])
        # No HTTP request exists here, so the token could only be made with an environment.
        self.assertEqual(
            values["access_token"],
            payment_utils.generate_access_token(tx.reference, tx.id, env=self.env))
        for other in ((tx.reference, tx.id + 1), ("other", tx.id), (tx.id, tx.reference)):
            self.assertNotEqual(
                values["access_token"],
                payment_utils.generate_access_token(*other, env=self.env))

    def test_the_redirect_form_is_a_get_form_to_the_payment_page(self):
        tx = self.new_transaction()
        processing = tx._get_processing_values()
        html = str(processing["redirect_form_html"])
        self.assertIn('action="/payment/bsv/pay/%s"' % tx.id, html)
        self.assertIn('method="get"', html)
        self.assertIn('name="access_token"', html)
        self.assertEqual(tx._bsv_invoice().transaction_id, tx)


@tagged("post_install", "-at_install", "payment_bsv")
class TestHandoutGates(HandoutCase):
    """Every failed gate makes the payment fail with one text, and nothing is reserved."""

    def assert_unavailable(self, tx=None):
        tx = tx or self.new_transaction()
        error = self.fails(tx)
        self.assertEqual(error.args[0], NOT_CREATED)
        self.assertFalse(tx._bsv_invoice())
        self.key.invalidate_recordset()
        self.assertEqual(self.key.next_index, 0, "no address is taken")

    def test_the_healthy_provider_hands_out(self):
        _tx, invoice = self.handed_out()
        self.assertTrue(invoice)

    def test_each_gate_fails_alone(self):
        old = fields.Datetime.now() - timedelta(minutes=16)
        stale_cron = fields.Datetime.now() - timedelta(minutes=11)
        chain_cases = [
            {"synced": False},
            {"floor_tripped": True},
            {"last_ok_at": old},
            {"last_ok_at": False},
            {"last_ok_bsva": old},
            {"last_ok_bitails": old},
            {"last_ok_bitails": False},
            {"last_cron_ok_at": stale_cron},
            {"last_cron_ok_at": False},
        ]
        for values in chain_cases:
            self.heal()
            self.chain_row(self.network).write(values)
            with self.subTest(values=values):
                self.assert_unavailable()
        self.heal()
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = False
        with self.subTest("cron switched off"):
            self.assert_unavailable()
        self.heal()
        self.provider.sudo().bsv_key_id = False
        with self.subTest("no wallet key"):
            self.assert_unavailable()
        self.provider.sudo().bsv_key_id = self.key
        # A copy of the database is neutralized, not recognised by a stored identity.
        self.env["ir.config_parameter"].sudo().set_str("database.uuid", "another-database")
        with self.subTest("database identity changed"):
            self.assertTrue(self.handed_out()[1])

    def test_a_cron_that_ran_nine_minutes_ago_is_fine(self):
        self.chain_row(self.network).last_cron_ok_at = fields.Datetime.now() - timedelta(minutes=9)
        self.assertTrue(self.handed_out()[1])

    def test_no_rate_for_the_currency_fails_the_payment_with_the_one_text(self):
        self.env["payment.bsv.rate"].search([]).unlink()
        self.mc.fail("coingecko", "timeout")
        self.mc.fail("bananablocks", "timeout")
        self.assert_unavailable()

    def test_the_failure_text_names_bitcoin_sv_and_asks_to_try_again(self):
        self.assertEqual(
            NOT_CREATED,
            "Bitcoin SV: Technical error. Please try again later.")
        self.assertNotIn("choose another payment method", NOT_CREATED)

    def test_only_the_online_redirect_operation_is_supported(self):
        tx = self.new_transaction(operation="validation")
        with self.assertRaises(ValidationError), mute_logger(TX_MODULE):
            self.hand_out(tx)
        self.assertFalse(tx._bsv_invoice())

    def test_tokenization_and_validation_never_offer_the_provider(self):
        self.provider.write({"is_published": True})
        company, partner = self.env.company, self.env.user.partner_id
        find = self.env["payment.provider"]._find_available_providers
        currency = self.env.company.currency_id.id
        self.assertIn(self.provider, find(company.id, partner.id, 10.0, currency_id=currency))
        self.assertNotIn(self.provider, find(
            company.id, partner.id, 10.0, currency_id=currency, force_tokenization=True))
        self.assertNotIn(self.provider, find(
            company.id, partner.id, 0.0, currency_id=currency, is_validation=True,
            force_tokenization=True))
        self.assertFalse(self.provider.allow_tokenization)
        self.assertFalse(self.provider.support_tokenization)

    def find(self, report=None, currency=None):
        currency = currency or self.env.company.currency_id
        return self.env["payment.provider"]._find_available_providers(
            self.env.company.id, self.env.user.partner_id.id, 10.0,
            currency_id=currency.id, report=report)

    def test_the_method_is_offered_while_the_chain_data_or_the_scheduler_is_not_fresh(self):
        self.provider.write({"is_published": True})
        for values in ({"synced": False}, {"floor_tripped": True}, {"last_ok_bsva": False},
                       {"last_cron_ok_at": False}):
            self.heal()
            self.chain_row(self.network).write(values)
            with self.subTest(values=values):
                self.assertIn(self.provider, self.find())
        self.heal()
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = False
        self.assertIn(self.provider, self.find())

    def test_a_currency_that_no_rate_source_quotes_hides_the_method_and_names_its_reason(self):
        self.provider.write({"is_published": True})
        self.env["payment.bsv.rate"].search([]).unlink()
        # CoinGecko answers without a rate, and BananaBlocks does not list the currency.
        swiss = self.env.ref("base.CHF")
        swiss.active = True
        self.assertEqual(self.provider._bsv_gate_failed(swiss, rate_only=True), "rate")
        self.assertEqual(self.provider._bsv_unavailable_reason(swiss),
                         "Currency rate unavailable.")

    def test_both_price_services_down_keeps_the_method_and_pay_fails_with_the_one_text(self):
        self.provider.write({"is_published": True})
        self.env["payment.bsv.rate"].search([]).unlink()
        self.mc.fail("coingecko", "429")
        self.mc.fail("bananablocks", "timeout")
        self.assertIn(self.provider, self.find())
        self.assert_unavailable()

    def test_one_source_without_the_currency_and_the_other_down_keeps_the_method(self):
        self.provider.write({"is_published": True})
        self.env["payment.bsv.rate"].search([]).unlink()
        code = self.env.company.currency_id.name.lower()
        del self.mc.rates["coingecko"][code]
        self.mc.fail("bananablocks", "timeout")
        self.assertIn(self.provider, self.find())


class HistoryCase(HandoutCase):
    """Helpers of the address check tests."""

    def addresses(self, start, stop):
        return [self.key._bsv_address(index) for index in range(start, stop)]

    def history_requests(self, before):
        """`(family, [addresses])` of each history request made since request number `before`."""
        asked = []
        for request in self.mc.requests[before:]:
            if request["url"].endswith("/addresses/history/all"):
                body = json.loads(request["body"].decode("utf-8"))
                asked.append((request["service"], body["addresses"]))
            elif request["service"] == "bitails" and "/history" in request["url"]:
                asked.append(("bitails", [request["url"].split("/address/")[1].split("/")[0]]))
        return asked

    def unblock(self):
        """Let every service be called again, as after a pause that is over."""
        self.env["payment.bsv.service"].search([]).write({"blocked_until": False})


@tagged("post_install", "-at_install", "payment_bsv")
class TestHandoutHistory(HistoryCase):
    """Used addresses are passed over. The addresses ahead are read 20 per history call."""

    def test_an_address_that_a_payment_record_already_holds_is_skipped(self):
        # A payment record stored index 0 of this key, as an older setup could have left it.
        stored = self.make_payment()
        self.assertEqual(stored.derivation_index, 0)
        before = len(self.mc.requests)
        tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)
        self.assertEqual(invoice.address, self.key._bsv_address(1))
        self.assertEqual(tx._bsv_invoice(), invoice)
        # The address the payment record holds is not asked about.
        self.assertEqual(self.history_requests(before), [("bsva", self.addresses(1, 20))])
        self.key.invalidate_recordset()
        self.assertEqual(self.key.next_index, 2)

    def test_one_history_call_reads_the_next_twenty_addresses(self):
        before = len(self.mc.requests)
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 0)
        self.assertEqual(self.history_requests(before), [("bsva", self.addresses(0, 20))])

    def test_an_address_with_confirmed_history_is_skipped(self):
        self.mc.add_payment(self.key._bsv_address(0), TXID_A, 10)
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)

    def test_an_address_with_an_unconfirmed_payment_is_skipped(self):
        self.pay(self.key._bsv_address(0), 5000)
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)

    def test_a_payment_that_whatsonchain_lists_decides_without_bitails(self):
        self.pay(self.key._bsv_address(0), 5000)
        self.assertEqual(self.mc.chains["test"].history(self.key._bsv_address(0))[0], [])
        before = len(self.mc.requests)
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)
        self.assertEqual(self.history_requests(before), [("bsva", self.addresses(0, 20))])

    def test_a_listed_pending_payment_counts_even_when_its_list_carries_an_error(self):
        self.pay(self.key._bsv_address(0), 5000)
        # Every unconfirmed list says "truncated": address 0 lists its payment, the others list
        # nothing, so only address 1 goes on to Bitails.
        self.mc.fail("bsva", "truncated", only="history")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bitails", [self.key._bsv_address(1)])])

    def test_the_first_family_that_answers_decides_with_the_full_budget(self):
        woc = self.env.ref("payment_bsv.service_woc_test")
        woc.write({
            "budget_per_min": 10, "budget_per_day": 100, "window_start": False,
            "used_in_window": 0, "day_start": False, "used_today": 0})
        before = len(self.mc.calls)
        self.handed_out()
        families = {c[0] for c in self.mc.calls[before:] if "history" in c[2]}
        self.assertEqual(families, {"bsva"})
        woc.invalidate_recordset()
        self.assertEqual(woc.used_in_window, 1)
        # 70 % of 10 calls is 7; the hand-out may use all 10.
        woc.write({"used_in_window": 8, "window_start": fields.Datetime.now()})
        self.assertTrue(self.handed_out()[1])

    def test_a_full_second_is_waited_out_and_not_a_failure(self):
        woc = self.env.ref("payment_bsv.service_woc_test")
        woc.write({"budget_per_sec": 1, "used_in_second": 0, "second_start": False})
        self.env.flush_all()
        waits = []
        with patch(SERVICE_MODULE + ".time.sleep", side_effect=lambda s: (waits.append(s), real_sleep(s))):
            self.assertTrue(woc._claim())
            self.assertTrue(woc._claim())
        # The second call went into a new second, after one wait at most for its start.
        woc.invalidate_recordset()
        self.assertEqual(woc.used_in_second, 1)
        self.assertLessEqual(len(waits), 1)
        self.assertLessEqual(sum(waits), 1.005)

    def take_whatsonchain_seconds(self):
        """Every second of WhatsOnChain test is taken, for the next hour."""
        woc = self.env.ref("payment_bsv.service_woc_test")
        woc.write({"budget_per_sec": 1})
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE payment_bsv_service SET used_in_second = 1, second_start = "
            "date_trunc('second', clock_timestamp() AT TIME ZONE 'UTC') + interval '1 hour' "
            "WHERE id = %s", (woc.id,))
        self.env.invalidate_all()
        return woc

    def test_the_hand_out_waits_for_a_free_whatsonchain_second_and_asks_no_other_service(self):
        woc = self.take_whatsonchain_seconds()
        waits = []

        def wait(seconds):
            # The next second is free.
            waits.append(seconds)
            self.env.cr.execute(
                "UPDATE payment_bsv_service SET second_start = NULL WHERE id = %s", (woc.id,))

        before = len(self.mc.requests)
        with patch(SERVICE_MODULE + ".time.sleep", side_effect=wait):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 0)
        self.assertEqual(self.history_requests(before), [("bsva", self.addresses(0, 20))])
        # The wait lasts until the next second starts.
        self.assertEqual(len(waits), 1)
        self.assertTrue(0 < waits[0] <= 1.005, waits[0])
        woc.invalidate_recordset()
        self.assertEqual(woc.used_in_second, 1)
        self.assertTrue(woc.second_start)

    def test_a_whatsonchain_second_still_full_after_one_wait_leaves_the_check_to_bitails(self):
        self.take_whatsonchain_seconds()
        before = len(self.mc.requests)
        with patch(SERVICE_MODULE + ".time.sleep") as sleep, mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(invoice.derivation_index, 0)
        self.assertEqual(self.history_requests(before), [("bitails", [self.key._bsv_address(0)])])

    def test_a_paused_service_is_not_waited_for(self):
        woc = self.env.ref("payment_bsv.service_woc_test")
        woc.write({"budget_per_sec": 1, "used_in_second": 1,
                   "second_start": fields.Datetime.now() + timedelta(seconds=5),
                   "blocked_until": fields.Datetime.now() + timedelta(minutes=1)})
        self.env.flush_all()
        with patch(SERVICE_MODULE + ".time.sleep") as sleep:
            self.assertFalse(woc._claim())
        sleep.assert_not_called()

    def test_nineteen_used_addresses_are_skipped_and_the_twentieth_is_given(self):
        for index in range(19):
            self.mc.add_payment(self.key._bsv_address(index), TXID_A, 10)
        before = len(self.mc.requests)
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 19)
        self.assertEqual(self.history_requests(before), [("bsva", self.addresses(0, 20))])

    def test_twenty_five_used_addresses_take_two_history_calls(self):
        for index in range(25):
            self.mc.add_payment(self.key._bsv_address(index), TXID_A, 10)
        before = len(self.mc.requests)
        _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 25)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bsva", self.addresses(20, 40))])
        self.key.invalidate_recordset()
        self.assertEqual(self.key.next_index, 26)

    def test_the_attempt_limit_fails_the_payment_and_logs(self):
        self.assertEqual(MAX_ATTEMPTS, 1000)
        for index in range(30):
            self.mc.add_payment(self.key._bsv_address(index), TXID_A, 10)
        tx = self.new_transaction()
        with patch(TX_MODULE + ".MAX_ATTEMPTS", 25), patch(TX_MODULE + "._logger") as log:
            self.assertEqual(self.fails(tx).args[0], NOT_CREATED)
        self.assertFalse(tx._bsv_invoice())
        self.key.invalidate_recordset()
        self.assertEqual(self.key.next_index, 25)
        log.error.assert_called_once_with(NO_ADDRESS_LOG, tx.reference)
        self.assertFalse(self.env["mail.mail"].search([("email_to", "=", "merchant@example.com")]))
        self.assertFalse(self.env["mail.activity"].search([("note", "like", "unused address")]))

    def test_a_whatsonchain_failure_passes_the_question_to_bitails(self):
        for mode in ("timeout", "429", "500", "garbage", "truncated"):
            self.mc.heal()
            self.mc.fail("bsva", mode, only="history")
            self.heal()
            self.unblock()
            before = len(self.mc.requests)
            with self.subTest(mode=mode), mute_logger(TX_MODULE):
                _tx, invoice = self.handed_out()
                asked = self.history_requests(before)
                self.assertEqual([family for family, _addresses in asked], ["bsva", "bitails"])
                self.assertEqual(asked[1][1], [invoice.address])

    def test_bitails_sees_a_pending_payment_when_whatsonchain_fails(self):
        # The documentation of Bitails does not say whether its history lists mempool
        # transactions. When it does, the address is passed over.
        self.mc.bitails_lists_mempool = True
        self.pay(self.key._bsv_address(0), 5000)
        self.mc.fail("bsva", "timeout", only="history")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)),
            ("bitails", [self.key._bsv_address(0)]), ("bitails", [self.key._bsv_address(1)])])

    def test_a_pending_payment_bitails_does_not_list_is_not_seen_when_whatsonchain_fails(self):
        # The documented Bitails history lists only transactions in blocks.
        self.assertFalse(self.mc.bitails_lists_mempool)
        self.pay(self.key._bsv_address(0), 5000)
        self.mc.fail("bsva", "timeout", only="history")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        # Bitails lists nothing for the address: it counts as unused and is handed out.
        self.assertEqual(invoice.derivation_index, 0)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bitails", [self.key._bsv_address(0)])])

    def test_bitails_reads_one_address_at_a_time_up_to_the_first_unused(self):
        for index in range(2):
            self.mc.add_payment(self.key._bsv_address(index), TXID_A, 10)
        self.mc.fail("bsva", "500", only="history")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 2)
        self.assertEqual(self.history_requests(before)[1:], [
            ("bitails", [address]) for address in self.addresses(0, 3)])
        self.key.invalidate_recordset()
        self.assertEqual(self.key.next_index, 3)

    def test_the_log_names_the_service_that_gave_no_answer(self):
        self.mc.fail("bsva", "timeout", only="history")
        with self.assertLogs(TX_MODULE, level="INFO") as logs:
            self.handed_out()
        self.assertIn("Bitcoin SV address check: WhatsOnChain (test) gave no answer that can be used.",
                      "\n".join(logs.output))
        self.assertNotIn(" bsva ", "\n".join(logs.output))

    def test_an_address_no_service_answers_for_is_handed_out(self):
        for service, mode in (("bitails", "500"), ("bitails", "garbage"), ("bitails", "timeout")):
            self.mc.heal()
            self.mc.fail("bsva", "timeout", only="history")
            self.mc.fail(service, mode, only="history")
            before = len(self.mc.requests)
            with self.subTest(service=service, mode=mode), mute_logger(TX_MODULE):
                tx = self.new_transaction()
                self.hand_out(tx)
                invoice = tx._bsv_invoice()
                self.assertTrue(invoice)
                self.assertEqual([family for family, _addresses in self.history_requests(before)],
                                 ["bsva", "bitails"])
                self.assertEqual(invoice.issued_height, self.chain_row(self.network).agreed_height)

    def test_old_money_on_an_address_no_service_answered_for_is_not_counted(self):
        address = self.key._bsv_address(0)
        old = self.pay(address, 5000, confirmed=True)
        self.chain.mine()
        # The tip of Bitails is read again, so that the agreed tip moves up to the new blocks.
        self.chain_row(self.network).last_ok_bitails = fields.Datetime.now() - timedelta(minutes=11)
        self.sync()
        self.heal()
        self.mc.fail("bsva", "timeout", only="history")
        self.mc.fail("bitails", "timeout", only="history")
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.address, address)
        self.assertLess(self.chain.block_of(old.txid).height, invoice.issued_height)
        self.mc.heal()
        with mute_logger(CHECK_MODULE):
            self.run_check(30, network=self.network)
        output = invoice.output_ids
        self.assertEqual(output.txid, old.txid)
        self.assertTrue(output.before_issue)
        self.assertFalse(output.counted)
        self.assertEqual((invoice.status, invoice.received_sats, invoice.odoo_target),
                         ("new", 0, "draft"))

    def test_any_other_failure_is_shown_as_unavailable(self):
        tx = self.new_transaction()
        with patch.object(type(tx), "_bsv_new_address", side_effect=RuntimeError("boom")):
            with self.assertRaises(ValidationError) as caught, mute_logger(TX_MODULE):
                self.hand_out(tx)
        self.assertEqual(caught.exception.args[0], NOT_CREATED)


@tagged("post_install", "-at_install", "payment_bsv")
class TestHandoutMainNetwork(HistoryCase):
    """The live provider asks WhatsOnChain, then BananaBlocks, then Bitails."""

    network = "main"

    def test_whatsonchain_is_asked_first(self):
        before = len(self.mc.requests)
        _tx, invoice = self.handed_out()
        self.assertEqual((invoice.network, invoice.is_live), ("main", True))
        self.assertEqual(self.history_requests(before), [("bsva", self.addresses(0, 20))])

    def test_a_whatsonchain_outage_passes_to_bananablocks(self):
        self.mc.fail("bsva", "500", only="history")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 0)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bananablocks", self.addresses(0, 20))])

    def test_an_empty_list_that_bananablocks_cannot_vouch_for_passes_to_bitails(self):
        self.mc.fail("bsva", "500", only="history")
        self.mc.fail("bananablocks", "unreliable")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 0)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bananablocks", self.addresses(0, 20)),
            ("bitails", [self.key._bsv_address(0)])])

    def test_a_pending_payment_that_bananablocks_lists_counts_even_when_flagged_unreliable(self):
        self.pay(self.key._bsv_address(0), 7000)
        self.mc.fail("bsva", "500", only="history")
        self.mc.fail("bananablocks", "unreliable")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)
        # BananaBlocks decides address 0; only address 1 goes on to Bitails.
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bananablocks", self.addresses(0, 20)),
            ("bitails", [self.key._bsv_address(1)])])

    def test_an_unconfirmed_payment_seen_by_bananablocks_is_skipped(self):
        self.pay(self.key._bsv_address(0), 7000)
        self.mc.fail("bsva", "timeout", only="history")
        before = len(self.mc.requests)
        with mute_logger(TX_MODULE):
            _tx, invoice = self.handed_out()
        self.assertEqual(invoice.derivation_index, 1)
        self.assertEqual(self.history_requests(before), [
            ("bsva", self.addresses(0, 20)), ("bananablocks", self.addresses(0, 20))])

    def test_no_main_family_answering_hands_out_the_address(self):
        for service in ("bsva", "bananablocks", "bitails"):
            self.mc.fail(service, "500", only="history")
        before = len(self.mc.requests)
        tx = self.new_transaction()
        with mute_logger(TX_MODULE):
            self.hand_out(tx)
        self.assertEqual(tx._bsv_invoice().derivation_index, 0)
        self.assertEqual([family for family, _addresses in self.history_requests(before)],
                         ["bsva", "bananablocks", "bitails"])

    def test_the_whatsonchain_used_call_is_never_made(self):
        self.handed_out()
        self.assertFalse([c for c in self.mc.calls if "/used" in c[2]])


@tagged("post_install", "-at_install", "payment_bsv")
class TestHandoutSharedKey(HandoutCase):
    """Two providers in two companies on one key never get the same address."""

    def test_two_providers_of_two_companies_share_the_counter(self):
        other_company = self.env["res.company"].create({"name": "Second shop"})
        other = self.provider.copy({"name": "Bitcoin SV (second shop)", "company_id": other_company.id})
        other.write({"bsv_key_id": self.key.id})
        self.assertEqual(other.sudo().bsv_key_id, self.key)
        tx_one, first = self.handed_out()
        tx_two = self.new_transaction(provider=other)
        self.hand_out(tx_two)
        second = tx_two._bsv_invoice()
        self.assertEqual((first.derivation_index, second.derivation_index), (0, 1))
        self.assertNotEqual(first.address, second.address)
        self.assertEqual(tx_one.company_id, self.provider.company_id)
        self.assertEqual(second.company_id, other_company)
        self.assertEqual((first.key_id, second.key_id), (self.key, self.key))


@tagged("post_install", "-at_install", "payment_bsv")
class TestNoSecondPaymentRefusal(HandoutCase):
    """The module refuses no second payment of its own: Odoo's guards apply."""

    def setUp(self):
        super().setUp()
        self.move = self.make_customer_invoice()

    def attempt(self, **values):
        return self.new_transaction(invoice_ids=[(6, 0, self.move.ids)], **values)

    def test_a_pending_payment_does_not_block_a_second_one(self):
        first = self.attempt()
        self.hand_out(first)
        self.set_state(first, "pending")
        second = self.attempt()
        self.hand_out(second)
        self.assertTrue(second._bsv_invoice())
        self.assertNotEqual(first._bsv_invoice().address, second._bsv_invoice().address)

    def test_a_draft_payment_that_holds_part_of_the_money_does_not_block_a_second_one(self):
        first = self.attempt()
        self.hand_out(first)
        invoice = first._bsv_invoice()
        self.pay(invoice.address, 5000)
        self.run_check(seconds=30, network="test")
        self.assertGreater(invoice.received_sats, 0)
        self.assertEqual(first.state, "draft")
        second = self.attempt()
        self.hand_out(second)
        self.assertTrue(second._bsv_invoice())

    def test_the_module_has_no_guard_method_and_no_text_for_it(self):
        self.assertFalse(hasattr(type(self.attempt()), "_bsv_second_payment_guard"))


@tagged("post_install", "-at_install", "payment_bsv")
class TestConcurrencyErrors(HandoutCase):
    """A concurrency error is never shown as "not available": Odoo retries the request."""

    def test_a_serialization_failure_after_five_tries_propagates(self):
        calls = []

        class Failing:
            def __enter__(self):
                calls.append("open")
                return self

            def __exit__(self, *args):
                return False

            def execute(self, *args, **kwargs):
                raise psycopg2.errors.SerializationFailure()

        slept = []
        with patch.object(self.env.registry, "cursor", lambda *a, **k: Failing()), \
                patch(TX_MODULE + ".time.sleep", slept.append), \
                patch(TX_MODULE + ".random.uniform", lambda low, high: high):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                self.env["payment.transaction"]._bsv_reserve_index(self.key)
        self.assertEqual(len(calls), 5)
        self.assertEqual([round(x, 2) for x in slept], [0.2, 0.4, 0.6, 0.8])

    def test_the_hand_out_lets_concurrency_errors_through(self):
        for error in (psycopg2.errors.SerializationFailure(), psycopg2.errors.LockNotAvailable()):
            tx = self.new_transaction()
            with self.subTest(error=type(error).__name__):
                with patch.object(type(tx), "_bsv_reserve_index", side_effect=error):
                    with self.assertRaises(type(error)):
                        self.hand_out(tx)


@tagged("post_install", "-at_install", "payment_bsv")
class TestIndexTwoCursorsAtOnce(TransactionCase):
    """Two real database connections take an index at the same moment.

    The first holds its change uncommitted, the second waits, gets a serialization failure when
    the first commits, and takes the next index on its second try.
    """

    def setUp(self):
        super().setUp()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            self.key_id = env["payment.bsv.key"].create({"xpub": TPUB3["extended_key"]}).id
        self.addCleanup(self._remove_key)

    def _remove_key(self):
        with self.registry.cursor() as cr:
            cr.execute("DELETE FROM payment_bsv_key WHERE id = %s", (self.key_id,))

    def _next_index(self):
        with self.registry.cursor() as cr:
            cr.execute("SELECT next_index FROM payment_bsv_key WHERE id = %s", (self.key_id,))
            return cr.fetchone()[0]

    def test_the_second_cursor_waits_fails_once_and_takes_the_next_index(self):
        taken, failures, errors = {}, [], []
        holding, release = threading.Event(), threading.Event()
        registry = self.registry

        def first():
            try:
                with registry.cursor() as cr:
                    cr.execute(
                        "UPDATE payment_bsv_key SET next_index = next_index + 1 "
                        "WHERE id = %s RETURNING next_index - 1", (self.key_id,))
                    taken["first"] = cr.fetchone()[0]
                    holding.set()
                    release.wait(20)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                holding.set()

        # Built here: a thread cannot look the registry up while the module tests run.
        transactions = self.env["payment.transaction"]
        key = self.env["payment.bsv.key"].browse(self.key_id)

        def second():
            try:
                taken["second"] = transactions._bsv_reserve_index(key)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def wait_then_record(low, high):
            failures.append((low, high))
            return 0

        with patch(TX_MODULE + ".random.uniform", wait_then_record), mute_logger("odoo.sql_db"):
            holder = threading.Thread(target=first)
            holder.start()
            self.assertTrue(holding.wait(20))
            waiter = threading.Thread(target=second)
            waiter.start()
            waiter.join(1.0)
            self.assertTrue(waiter.is_alive(), "the second cursor waits for the first")
            release.set()
            holder.join(20)
            waiter.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(taken, {"first": 0, "second": 1})
        self.assertEqual(failures, [(0, 0.2)], "one failure, then the second try worked")
        self.assertEqual(self._next_index(), 2)
