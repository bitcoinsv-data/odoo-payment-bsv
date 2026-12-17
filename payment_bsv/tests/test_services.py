"""Outside services: budget, pauses, source order and Test Connection."""

import math
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import psycopg2.errors
from lxml import etree

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from ..bsv_core.errors import TooLarge
from ._chain_case import ChainCase
from .test_key_setup import TPUB0, XPUB0, receive_addresses

ADDRESS = "mipcBbFg9gMiCh81Kj8tqqdgoZub1ZJRfn"
SERVICE_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_service"


@tagged("post_install", "-at_install", "payment_bsv")
class TestServiceCalls(ChainCase):

    def service(self, xmlid):
        return self.env.ref("payment_bsv.%s" % xmlid)

    def test_a_good_answer_is_recorded_and_clears_the_last_error(self):
        woc = self.service("service_woc_main")
        woc.write({"last_error": "Status 500"})
        self.assertEqual(self.Service._tip("main", "bsva")["height"], self.mc.main.tip.height)
        woc.invalidate_recordset()
        self.assertTrue(woc.last_ok_at)
        self.assertFalse(woc.last_error)

    def test_retry_after_pauses_the_service(self):
        woc = self.service("service_woc_main")
        self.mc.fail("bsva", "429")
        self.assertIsNone(self.Service._tip("main", "bsva"))
        self.assertEqual(woc.last_error, "Status 429")
        self.assertTrue(woc.blocked_until > fields.Datetime.now() + timedelta(seconds=50))
        self.assertEqual(self.mc.count("bsva"), 1)
        self.mc.heal()
        self.assertIsNone(self.Service._tip("main", "bsva"))
        self.assertEqual(self.mc.count("bsva"), 1)

    def test_a_503_with_a_short_retry_after_pauses_it_briefly(self):
        bb = self.service("service_bb_main")
        self.mc.fail("bananablocks", "503")
        self.assertIsNone(self.Service._tip("main", "bananablocks"))
        pause = bb.blocked_until - fields.Datetime.now()
        self.assertTrue(timedelta(seconds=1) < pause <= timedelta(seconds=6), pause)

    def test_a_failure_without_a_status_pauses_nothing(self):
        woc = self.service("service_woc_main")
        self.mc.fail("bsva", "timeout")
        self.assertIsNone(self.Service._tip("main", "bsva"))
        self.assertEqual(woc.last_error, "No answer")
        self.assertFalse(woc.blocked_until)
        self.mc.fail("bsva", "500")
        self.assertIsNone(self.Service._tip("main", "bsva"))
        self.assertEqual(woc.last_error, "Status 500")
        self.assertFalse(woc.blocked_until)

    def test_a_bad_answer_is_no_answer(self):
        self.mc.fail("bsva", "garbage")
        self.assertIsNone(self.Service._tip("main", "bsva"))
        self.assertEqual(self.service("service_woc_main").last_error, "not_json")

    def test_budget_keeps_30_percent_free_for_new_customers(self):
        woc = self.service("service_woc_main")
        woc.budget_per_min = 10
        for _ in range(7):
            self.assertTrue(woc._claim(1))
        self.assertFalse(woc._claim(1))
        for _ in range(3):
            self.assertTrue(woc._claim(1, full_budget=True))
        self.assertFalse(woc._claim(1, full_budget=True))

    def test_the_share_is_computed_in_whole_numbers(self):
        bb = self.service("service_bb_main")
        bb.budget_per_min = 180
        self.assertEqual(sum(1 for _ in range(130) if bb._claim(1)), 126)
        self.assertEqual(sum(1 for _ in range(60) if bb._claim(1, full_budget=True)), 54)

    @contextmanager
    def failing_updates(self, marker, times=None):
        """Make the status `UPDATE`s that hold `marker` fail like a concurrent claim does."""
        real = self.env.registry.cursor
        failures = {"left": times, "count": 0}

        class Wrapper:
            def __init__(self, cr):
                self._cr = cr

            def execute(self, query, params=None):
                if marker in query and (failures["left"] is None or failures["left"] > 0):
                    failures["count"] += 1
                    if failures["left"] is not None:
                        failures["left"] -= 1
                    raise psycopg2.errors.SerializationFailure()
                return self._cr.execute(query, params)

            def __getattr__(self, name):
                return getattr(self._cr, name)

        @contextmanager
        def cursor(*args, **kwargs):
            with real(*args, **kwargs) as cr:
                yield Wrapper(cr)

        with patch.object(self.env.registry, "cursor", cursor),                 patch("odoo.addons.payment_bsv.models.payment_bsv_service.time.sleep"):
            yield failures

    def test_a_good_answer_survives_a_failed_status_write(self):
        woc = self.service("service_woc_main")
        with self.failing_updates("SET last_ok_at") as failures:
            ok, value = woc._ask(lambda s: s._read_client().chain_info())
        self.assertTrue(ok)
        self.assertTrue(value)
        self.assertEqual(failures["count"], 3)

    def test_a_failed_answer_is_still_reported_when_its_note_cannot_be_written(self):
        woc = self.service("service_woc_main")
        self.mc.fail("bsva", "timeout")
        with self.failing_updates("SET last_error") as failures:
            ok, text = woc._ask(lambda s: s._read_client().chain_info())
        self.assertEqual((ok, text), (False, "No answer"))
        self.assertEqual(failures["count"], 3)

    def test_a_status_write_is_tried_again_after_one_failure(self):
        woc = self.service("service_woc_main")
        woc.invalidate_recordset()
        self.assertFalse(woc.last_ok_at)
        with self.failing_updates("SET last_ok_at", times=1) as failures:
            ok, _value = woc._ask(lambda s: s._read_client().chain_info())
        self.assertTrue(ok)
        self.assertEqual(failures["count"], 1)
        woc.invalidate_recordset()
        self.assertTrue(woc.last_ok_at)

    def test_a_budget_of_one_leaves_nothing_for_the_other_callers(self):
        woc = self.service("service_woc_main")
        woc.budget_per_min = 1
        self.assertFalse(woc._claim(1))
        self.assertTrue(woc._claim(1, full_budget=True))
        self.assertFalse(woc._claim(1, full_budget=True))
        woc.budget_per_min = 0
        woc.budget_per_day = 1
        self.assertFalse(woc._claim(1))
        woc.budget_per_day = 0
        self.assertTrue(woc._claim(1))

    def test_a_service_without_budget_is_not_called(self):
        woc = self.service("service_woc_main")
        woc.budget_per_min = 2
        self.assertTrue(self.Service._tip("main", "bsva"))
        self.assertIsNone(self.Service._tip("main", "bsva"))
        self.assertEqual(self.mc.count("bsva"), 1)

    def test_day_budget_of_bitails(self):
        bitails = self.service("service_bitails_main")
        bitails.budget_per_day = 3
        # The share is 2 calls a day, so at most 1 an hour; the whole budget is 3 a day.
        self.assertTrue(bitails._claim(1))
        self.assertFalse(bitails._claim(1))
        self.assertTrue(bitails._claim(1, full_budget=True))
        self.assertTrue(bitails._claim(1, full_budget=True))
        self.assertFalse(bitails._claim(1, full_budget=True))
        # A new hour: the day is used up, so the share gets no call either.
        bitails.hour_start = fields.Datetime.now() - timedelta(hours=2)
        self.env.flush_all()
        self.assertFalse(bitails._claim(1))

    def test_the_share_lasts_the_whole_day_after_calls_with_the_whole_budget(self):
        bitails = self.service("service_bitails_test")
        # 16 hours of headers, tips and checks: the day count is past the share of 560.
        bitails.write({"used_today": 600, "day_start": fields.Datetime.now() - timedelta(hours=16),
                       "used_in_hour": 0, "hour_start": False})
        self.env.flush_all()
        # The share is held by the hour only, so the checks still get their 23 calls.
        self.assertEqual(sum(1 for _ in range(30) if bitails._claim(1)), 23)
        # The whole per-day budget is the limit of the day for every call.
        bitails.write({"used_today": 800, "used_in_hour": 0, "hour_start": False})
        self.env.flush_all()
        self.assertFalse(bitails._claim(1))
        self.assertFalse(bitails._claim(1, full_budget=True))

    def test_a_day_budget_is_spread_over_the_hours(self):
        bitails = self.service("service_bitails_main")
        # 800 a day: the share is 560, so 23 calls in one hour.
        self.assertEqual(sum(1 for _ in range(30) if bitails._claim(1)), 23)
        # A call with the whole budget is not held to the hour and does not count in it.
        self.assertTrue(bitails._claim(1, full_budget=True))
        bitails.invalidate_recordset()
        self.assertEqual((bitails.used_in_hour, bitails.used_today), (23, 24))
        bitails.hour_start = fields.Datetime.now() - timedelta(hours=2)
        self.env.flush_all()
        self.assertTrue(bitails._claim(1))
        bitails.invalidate_recordset()
        self.assertEqual((bitails.used_in_hour, bitails.used_today), (1, 25))

    def test_calls_with_the_whole_budget_leave_the_hour_to_the_checks(self):
        bitails = self.service("service_bitails_test")
        # A first header sync on the test network: one call per header, with the whole budget.
        for _ in range(51):
            self.assertTrue(bitails._claim(1, full_budget=True))
        bitails.invalidate_recordset()
        self.assertEqual((bitails.used_in_hour or 0, bitails.used_today), (0, 51))
        self.assertEqual(sum(1 for _ in range(30) if bitails._claim(1)), 23)

    def test_a_bitails_history_keeps_the_answers_read_before_a_refused_call(self):
        first, second = receive_addresses(TPUB0)[:2]
        self.mc.test.pay(first, 1000, confirmed=True)
        with patch.object(type(self.Service), "_claim", side_effect=[True, False]):
            answers = self.Service._history_family("test", "bitails", [first, second])
        self.assertEqual(list(answers), [first])
        self.assertEqual(len(answers[first]["confirmed"]), 1)
        # A failed call keeps them too.
        original = self.mc._bitails
        asked = []

        def bitails(service, network, chain, path):
            asked.append(path)
            if len(asked) > 1:
                return 500, {}, b"error"
            return original(service, network, chain, path)

        with patch.object(self.mc, "_bitails", bitails):
            answers = self.Service._history_family("test", "bitails", [first, second])
        self.assertEqual(list(answers), [first])

    def test_a_used_up_minute_takes_and_waits_for_no_second(self):
        woc = self.service("service_woc_main")
        woc.write({"budget_per_sec": 1, "budget_per_min": 10, "used_in_window": 7,
                   "window_start": fields.Datetime.now(), "used_in_second": 0, "second_start": False})
        self.env.flush_all()
        with patch(SERVICE_MODULE + ".time.sleep") as sleep:
            self.assertFalse(woc._claim(1))
        sleep.assert_not_called()
        woc.invalidate_recordset()
        self.assertFalse(woc.second_start)
        self.assertEqual(woc.used_in_window, 7)

    def test_whatsonchain_main_and_test_share_one_second(self):
        main = self.service("service_woc_main")
        test = self.service("service_woc_test")
        (main | test).write({"budget_per_sec": 1, "used_in_second": 0, "second_start": False})
        self.env.flush_all()
        self.assertTrue(test._claim(1))
        (main | test).invalidate_recordset()
        self.assertEqual((main.used_in_second, test.used_in_second), (1, 0))
        # The second of the shared window is full: the test network gets no call in it either.
        main.write({"used_in_second": 1, "second_start": fields.Datetime.now() + timedelta(seconds=5)})
        self.env.flush_all()
        with patch(SERVICE_MODULE + ".time.sleep"):
            self.assertFalse(test._claim(1))
        # Bitails main and test are two hosts, each with its own second.
        bitails = self.service("service_bitails_main") | self.service("service_bitails_test")
        bitails.write({"budget_per_sec": 10})
        self.assertEqual([service._second_row() for service in bitails], list(bitails))

    def test_a_full_second_is_waited_out_once_until_the_next_second(self):
        woc = self.service("service_woc_test")
        woc.write({"budget_per_sec": 1, "used_in_second": 1,
                   "second_start": fields.Datetime.now() + timedelta(seconds=5)})
        self.env.flush_all()
        # Every second is taken: one wait for the next second, then the call is not made.
        with patch(SERVICE_MODULE + ".time.sleep") as sleep:
            self.assertFalse(woc._claim(1))
        self.assertEqual(sleep.call_count, 1)
        self.assertTrue(0 < sleep.call_args[0][0] <= 1.005)
        # The next second is free: one wait, and the call is made in it.
        waits = []

        def next_second(seconds):
            waits.append(seconds)
            self.env.cr.execute(
                "UPDATE payment_bsv_service SET second_start = NULL WHERE id = %s", (woc.id,))

        self.env.invalidate_all()
        with patch(SERVICE_MODULE + ".time.sleep", side_effect=next_second):
            self.assertTrue(woc._claim(1))
        self.assertEqual(len(waits), 1)
        woc.invalidate_recordset()
        self.assertEqual(woc.used_in_second, 1)

    def test_tips_and_headers_use_the_whole_budget(self):
        # The shares are used up: the chain step still reads its tips and headers.
        for xmlid in ("service_woc_main", "service_bb_main"):
            service = self.service(xmlid)
            service.write({"used_in_window": service.budget_per_min * 7 // 10,
                           "window_start": fields.Datetime.now()})
        self.service("service_bitails_main").write(
            {"used_in_hour": 23, "hour_start": fields.Datetime.now()})
        self.env.flush_all()
        self.assertIsNone(self.Service._tip("main", "bsva"))
        result = self.step()
        self.assertTrue(result["agreed"], result)
        self.assertEqual(len(self.stored()), 160)

    def test_switched_off_service_is_skipped(self):
        self.service("service_bb_main").active = False
        self.assertIsNone(self.Service._tip("main", "bananablocks"))
        self.assertEqual(self.mc.calls, [])


@tagged("post_install", "-at_install", "payment_bsv")
class TestRawTransaction(ChainCase):

    def setUp(self):
        super().setUp()
        self.tx = self.mc.main.pay(ADDRESS, 1234)
        self.test_tx = self.mc.test.pay(ADDRESS, 55)

    def order(self):
        return [c[0] for c in self.mc.calls]

    def test_main_order_is_whatsonchain_bananablocks_bitails(self):
        self.mc.fail("bsva", "timeout")
        self.mc.fail("bananablocks", "timeout")
        self.assertEqual(self.Service._raw_tx("main", self.tx.txid), self.tx.hex)
        self.assertEqual(self.order(), ["bsva", "bananablocks", "bitails"])

    def test_first_family_is_enough(self):
        self.assertEqual(self.Service._raw_tx("main", self.tx.txid), self.tx.hex)
        self.assertEqual(self.order(), ["bsva"])

    def test_test_order_is_whatsonchain_then_bitails(self):
        self.mc.fail("bsva", "503")
        self.assertEqual(self.Service._raw_tx("test", self.test_tx.txid), self.test_tx.hex)
        self.assertEqual(self.order(), ["bsva", "bitails"])

    def test_an_answer_that_does_not_hash_to_the_txid_is_refused(self):
        self.mc.raw_tamper.add("bsva")
        self.assertEqual(self.Service._raw_tx("main", self.tx.txid), self.tx.hex)
        self.assertEqual(self.order(), ["bsva", "bananablocks"])

    def test_no_family_has_it(self):
        self.assertIsNone(self.Service._raw_tx("main", "ab" * 32))
        self.assertEqual(self.order(), ["bsva", "bananablocks", "bitails"])

    def test_a_transaction_above_the_cap_raises(self):
        self.mc.fail("bsva", "413")
        with self.assertRaises(TooLarge):
            self.Service._raw_tx("main", self.tx.txid)
        self.assertEqual(self.order(), ["bsva"])


@tagged("post_install", "-at_install", "payment_bsv")
class TestConnection(ChainCase):

    def setUp(self):
        super().setUp()
        self.key = self.env["payment.bsv.key"].create({
            "xpub": TPUB0["extended_key"], "confirmed": True})
        self.provider.sudo().write({"bsv_key_id": self.key.id, "is_live": False})
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = True
        self.chain_row("test").last_cron_ok_at = fields.Datetime.now()

    def failure(self):
        """The message of a failed test: a red notification that stays, then the form reloads."""
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["tag"], "display_notification")
        params = action["params"]
        self.assertEqual(params["title"], "Bitcoin SV")
        self.assertEqual(params["type"], "danger")
        self.assertTrue(params["sticky"])
        self.assertEqual(params["next"], {"type": "ir.actions.act_window_close"})
        self.assertEqual(self.provider.sudo().bsv_connection_status, "\u274c " + params["message"])
        return params["message"]

    def test_all_is_well_gives_one_notification(self):
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["tag"], "display_notification")
        params = action["params"]
        self.assertEqual(params["title"], "Bitcoin SV")
        self.assertEqual(params["message"], "Connection Test Successful!")
        self.assertEqual(params["type"], "success")
        self.assertEqual(params["next"], {"type": "ir.actions.client", "tag": "reload"})
        self.assertEqual(self.mc.count("bananablocks"), 0)
        self.assertEqual(self.mc.count("arc_gp"), 0)
        self.assertEqual(len(self.stored("test")), 30)

    def test_the_result_stays_on_the_form_as_the_connection_status(self):
        provider = self.provider.sudo()
        self.provider.action_bsv_test_connection()
        self.assertEqual(provider.bsv_connection_status, "\u2705 Connection Test Successful!")
        self.chain_row("test").last_cron_ok_at = fields.Datetime.now() - timedelta(minutes=11)
        self.assertEqual(
            self.failure(), "Connection test failed: The payment check is not running.")
        provider.invalidate_recordset(["bsv_connection_status"])
        self.assertEqual(
            provider.bsv_connection_status,
            "\u274c Connection test failed: The payment check is not running.")
        provider.action_bsv_disconnect()
        self.assertFalse(provider.bsv_connection_status)
        form = self.env["payment.provider"].get_view(view_type="form")["arch"]
        self.assertIn('<field name="bsv_connection_status" invisible="not bsv_connection_status"/>', form)

    def test_no_key(self):
        self.provider.sudo().bsv_key_id = False
        with self.assertRaises(UserError) as caught:
            self.provider.action_bsv_test_connection()
        self.assertEqual(caught.exception.args[0], "Provider Bitcoin SV is not properly configured.")

    def test_every_click_asks_whatsonchain_and_bitails_every_ten_minutes(self):
        self.provider.action_bsv_test_connection()
        calls = self.mc.count("bsva", "/chain/info")
        bitails = self.mc.count("bitails", "/block/latest")
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["params"]["type"], "success")
        self.assertEqual(self.mc.count("bsva", "/chain/info"), calls + 1)
        self.assertEqual(self.mc.count("bitails", "/block/latest"), bitails)
        self.chain_row("test").last_ok_bitails = fields.Datetime.now() - timedelta(minutes=11)
        self.provider.action_bsv_test_connection()
        self.assertEqual(self.mc.count("bitails", "/block/latest"), bitails + 1)

    def test_a_service_that_does_not_answer_at_the_click_is_the_reason(self):
        self.step("test")
        # Its last answer is recent, but it does not answer the click.
        self.mc.fail("bsva", "timeout")
        self.assertEqual(self.failure(), "Connection test failed: Connection failed")

    def test_a_service_silent_for_15_minutes_is_the_reason(self):
        self.step("test")
        self.chain_row("test").last_ok_bitails = fields.Datetime.now() - timedelta(minutes=16)
        self.mc.fail("bitails", "timeout")
        self.assertEqual(self.failure(), "Connection test failed: Connection failed")

    def test_no_outside_access_is_a_failed_connection_not_a_sync_problem(self):
        self.mc.fail("bsva", "timeout")
        self.mc.fail("bitails", "timeout")
        self.assertFalse(self.chain_row("test").synced)
        self.assertEqual(self.failure(), "Connection test failed: Connection failed")

    def test_a_service_busy_at_the_click_does_not_fail_the_test(self):
        self.step("test")
        # Bitails answered a minute ago and is asked again only after 10 minutes.
        self.mc.fail("bitails", "429")
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["params"]["type"], "success")

    def test_the_scheduler_not_running_is_the_reason(self):
        self.chain_row("test").last_cron_ok_at = fields.Datetime.now() - timedelta(minutes=11)
        self.assertEqual(
            self.failure(), "Connection test failed: The payment check is not running.")

    def test_right_after_confirm_the_test_waits_for_a_finished_scheduled_run(self):
        # The scheduler is on time: the job is due now.
        self.env.ref("payment_bsv.ir_cron_bsv_check").nextcall = fields.Datetime.now()
        self.chain_row("test").last_cron_ok_at = False
        wizard = self.env["payment.bsv.key.setup"].create({
            "provider_id": self.provider.id, "xpub_input": TPUB0["extended_key"]})
        wizard.action_next()
        wizard.action_confirm()
        self.assertEqual(
            self.failure(), "Connection test failed: The payment check is not running.")
        # The first header sync of the click is kept.
        self.assertEqual(len(self.stored("test")), 30)
        # The run that Confirm asked for has finished.
        self.chain_row("test").last_cron_ok_at = fields.Datetime.now()
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["params"]["type"], "success")

    def test_a_missing_rate_is_the_reason(self):
        self.mc.fail("coingecko", "timeout")
        self.mc.fail("bananablocks", "timeout")
        self.assertEqual(
            self.failure(),
            "Connection test failed: Currency rate unavailable.")

    def test_a_failed_floor_is_the_reason_without_the_old_header_text(self):
        now = fields.Datetime.now()
        self.chain_row("test").write({
            "synced": True, "floor_tripped": True, "last_ok_at": now,
            "last_ok_bsva": now, "last_ok_bitails": now})
        # The scheduled check holds the chain row: the click reads what it stored.
        self.enterContext(patch.object(
            type(self.Chain), "_step", lambda record, **kwargs: {"ran": False, "skipped": "locked"}))
        message = self.failure()
        self.assertEqual(
            message, "Connection test failed: BSV is not fully synched")
        self.assertNotIn("Header", message)

    def test_a_key_of_the_other_network_is_the_reason(self):
        key = self.env["payment.bsv.key"].create({"xpub": XPUB0["extended_key"], "confirmed": True})
        self.provider.sudo().bsv_key_id = key.id
        self.assertEqual(
            self.failure(),
            "Connection test failed: The wallet key is for the other network.")

    def test_an_unsynced_header_store_is_synced_first(self):
        self.assertFalse(self.chain_row("test").synced)
        self.provider.action_bsv_test_connection()
        self.assertTrue(self.chain_row("test").synced)
        calls = self.mc.count("bitails", "/block/header/height/")
        self.provider.action_bsv_test_connection()
        self.assertEqual(self.mc.count("bitails", "/block/header/height/"), calls)

    def test_the_scheduled_check_starts_the_first_sync(self):
        # A merchant who never clicks Test Connection: the scheduled check syncs the key's network.
        self.enterContext(patch.object(
            type(self.env["ir.cron"]), "_commit_progress", lambda *a, **k: math.inf))
        self.assertFalse(self.chain_row("test").synced)
        self.env["payment.bsv.invoice"]._cron_check()
        self.assertTrue(self.chain_row("test").synced)
        self.assertEqual(len(self.stored("test")), 30)
        self.assertFalse(self.chain_row("main").last_run_at)
        self.assertFalse(self.stored("main"))
        # The next run keeps the pace: no header is fetched again.
        calls = self.mc.count("bitails", "/block/header/height/")
        self.env["payment.bsv.invoice"]._cron_check()
        self.assertEqual(self.mc.count("bitails", "/block/header/height/"), calls)

    def test_the_scheduled_check_syncs_only_the_network_of_a_matching_key(self):
        # A main network key on a provider in test mode cannot take payments: no first sync.
        self.enterContext(patch.object(
            type(self.env["ir.cron"]), "_commit_progress", lambda *a, **k: math.inf))
        key = self.env["payment.bsv.key"].create({"xpub": XPUB0["extended_key"], "confirmed": True})
        self.provider.sudo().write({"bsv_key_id": key.id, "is_live": False})
        self.env["payment.bsv.invoice"]._cron_check()
        for network in ("main", "test"):
            self.assertFalse(self.chain_row(network).synced, network)
            self.assertFalse(self.stored(network), network)

    def test_live_mode_syncs_the_main_network(self):
        key = self.env["payment.bsv.key"].create({"xpub": XPUB0["extended_key"], "confirmed": True})
        self.provider.sudo().write({"bsv_key_id": key.id, "is_live": True})
        self.chain_row("main").last_cron_ok_at = fields.Datetime.now()
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["params"]["type"], "success")
        self.assertEqual(len(self.stored("main")), 160)

    def test_on_the_main_network_whatsonchain_alone_down_does_not_fail_the_test(self):
        key = self.env["payment.bsv.key"].create({"xpub": XPUB0["extended_key"], "confirmed": True})
        self.provider.sudo().write({"bsv_key_id": key.id, "is_live": True})
        self.chain_row("main").last_cron_ok_at = fields.Datetime.now()
        self.mc.fail("bsva", "timeout")
        action = self.provider.action_bsv_test_connection()
        self.assertEqual(action["params"]["type"], "success")
        # A second service down is one too many.
        self.mc.fail("bananablocks", "timeout")
        self.assertEqual(self.failure(), "Connection test failed: Connection failed")

    def test_the_provider_form_has_the_connection_buttons_and_no_test_payment(self):
        arch = self.env["payment.provider"].get_view(
            self.env.ref("payment_bsv.payment_provider_form").id)["arch"]
        for name in ("action_bsv_test_connection", "action_bsv_set_up_key", "action_bsv_disconnect"):
            self.assertIn('name="%s"' % name, arch)
        self.assertNotIn("action_bsv_test_payment", arch)

    def test_the_wallet_is_in_the_credentials_group_with_no_heading_of_its_own(self):
        # The wallet field sits directly in the Credentials group.
        arch = etree.fromstring(self.env["payment.provider"].get_view(
            self.env.ref("payment.payment_provider_form").id)["arch"])
        credentials = arch.xpath("//group[@name='provider_credentials']")[0]
        self.assertEqual(len(credentials.xpath("./group[@name='bsv_credentials'][not(@string)]/field[@name='bsv_key_id']")), 1)
        # "Set up a wallet" and "Replace wallet" open the same setup.
        for name, count in (("action_bsv_set_up_key", 2), ("action_bsv_disconnect", 1),
                            ("action_bsv_test_connection", 1)):
            self.assertEqual(len(credentials.xpath("./group/div/button[@name='%s']" % name)), count, name)
        note = credentials.xpath("./group/div[@name='bsv_privacy_note']")[0]
        self.assertIn("Once a wallet is set up", "".join(note.xpath(".//text()")))
        self.assertEqual(len(note.xpath("./ul/li")), 3)
        self.assertIn("the refund addresses customers enter", "".join(note.xpath(".//text()")))
        self.assertFalse(arch.xpath("//group[@name='bsv_wallet'] | //group[@string='Wallet']"))
