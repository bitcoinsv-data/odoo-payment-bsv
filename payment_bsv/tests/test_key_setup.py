import json
import logging
import os
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from lxml import etree

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.models import BaseModel
from odoo.tools import convert_file, file_open
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from .mock_chain import MockChain
from .test_i18n import ODOO_AGREED, _read as _read_translations

VECTORS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vectors", "keys", "bip32.json")
with open(VECTORS, encoding="utf-8") as _file:
    CASES = json.load(_file)["cases"]

XPUB0 = next(c for c in CASES if c["name"].startswith("depth 0 xpub (BIP32 test vector 1"))
XPUB3 = next(c for c in CASES if c["name"].startswith("depth 3 xpub (BIP32 test vector 1"))
TPUB0 = next(c for c in CASES if c["name"].startswith("depth 0 tpub"))
TPUB3 = next(c for c in CASES if c["name"].startswith("depth 3 tpub"))
XPRV = next(c for c in CASES if c["name"].startswith("xprv (BIP32 test vector 1"))["extended_key"]
TPRV = next(c for c in CASES if c["name"].startswith("tprv"))["extended_key"]
INVALID = [c for c in CASES if c["kind"] == "invalid"]
PRIVATE_WARNING = "Please provide your extended public key"
TXID_A = "aa" * 32
TXID_B = "bb" * 32


def receive_addresses(case, count=20):
    """Addresses 0/i of a vector case, from the vector file."""
    found = {}
    for item in case["derivations"]:
        parts = item["path"].split("/")
        if parts[0] == "0" and len(parts) == 2:
            found[int(parts[1])] = item["address"]
    return [found[i] for i in range(count)]


class KeyCase(TransactionCase):

    def setUp(self):
        super().setUp()
        # Separate cursors of the module then share the test's transaction.
        self.enterContext(self.registry_test_mode())

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Key = cls.env["payment.bsv.key"]
        cls.Setup = cls.env["payment.bsv.key.setup"]
        cls.provider = cls.env.ref("payment_bsv.payment_provider_bsv")

    def _key_rows_with(self, text):
        self.env.flush_all()
        self.env.cr.execute("SELECT count(*) FROM payment_bsv_key WHERE xpub LIKE %s", (text + "%",))
        return self.env.cr.fetchone()[0]

    def _setup(self, key_text, provider=None):
        return self.Setup.create({
            "provider_id": (provider or self.provider).id,
            "xpub_input": key_text,
        })

    def _confirm(self, key_text, provider=None):
        wizard = self._setup(key_text, provider)
        wizard.action_next()
        wizard.action_confirm()
        return (provider or self.provider).sudo().bsv_key_id


@tagged("post_install", "-at_install", "payment_bsv")
class TestPrivateKeyRefusal(KeyCase):

    def test_a_private_key_gives_no_popup_and_the_box_is_not_emptied(self):
        for private in (XPRV, TPRV):
            result = self.Key.onchange({"xpub": private}, ["xpub"], {"xpub": {}})
            self.assertNotIn("warning", result)
            self.assertNotIn("xpub", result.get("value", {}))
            result = self.Setup.onchange(
                {"xpub_input": private}, ["xpub_input"], {"xpub_input": {}})
            self.assertNotIn("warning", result)
            self.assertNotIn("xpub_input", result.get("value", {}))

    def test_a_private_key_is_refused_on_save_with_one_plain_error(self):
        for private in (XPRV, TPRV):
            with self.assertRaises(ValidationError) as caught:
                self.Setup.create({"provider_id": self.provider.id, "xpub_input": private})
            self.assertEqual(caught.exception.args[0], PRIVATE_WARNING)
            with self.assertRaises(ValidationError) as caught:
                self.Key.create({"xpub": private})
            self.assertEqual(caught.exception.args[0], PRIVATE_WARNING)

    def test_an_empty_box_gives_the_paste_text(self):
        with self.assertRaises(ValidationError) as caught:
            self._setup("").action_next()
        self.assertEqual(caught.exception.args[0], "Please provide your extended public key")

    @contextmanager
    def no_storage(self, *models):
        """Fail when the ORM stores anything for `models` inside the block.

        `assertRaises` rolls the transaction back, so counting rows afterwards proves nothing.
        """
        stored = []
        original_create, original_write = BaseModel._create, BaseModel._write

        def create(records, data_list):
            if records._name in models:
                stored.append(("create", records._name))
            return original_create(records, data_list)

        def write(records, vals):
            if records._name in models:
                stored.append(("write", records._name))
            return original_write(records, vals)

        with patch.object(BaseModel, "_create", create), patch.object(BaseModel, "_write", write):
            yield
        self.assertEqual(stored, [], "a private key reached the database")

    def test_key_create_and_write_leave_no_row(self):
        key = self.Key.create({"xpub": XPUB0["extended_key"]})
        for private in (XPRV, TPRV):
            with self.no_storage("payment.bsv.key"):
                with self.assertRaises(ValidationError):
                    self.Key.create({"xpub": private})
                with self.assertRaises(ValidationError):
                    key.write({"xpub": private})
        self.assertEqual(key.sudo().xpub, XPUB0["extended_key"])

    def test_wizard_save_leaves_no_row(self):
        wizard = self.Setup.create({"provider_id": self.provider.id})
        for private in (XPRV, TPRV):
            with self.no_storage("payment.bsv.key", "payment.bsv.key.setup"):
                with self.assertRaises(ValidationError):
                    self.Setup.web_save({"xpub_input": private, "provider_id": self.provider.id},
                                        {"xpub_input": {}})
                with self.assertRaises(ValidationError):
                    self.Setup.create({"xpub_input": private})
                with self.assertRaises(ValidationError):
                    wizard.write({"xpub_input": private})
        self.assertFalse(wizard.xpub_input)

    def test_vector_5_and_other_invalid_keys_refused(self):
        self.assertGreaterEqual(len(INVALID), 30)
        for case in INVALID:
            text = case["extended_key"]
            with self.assertRaises(ValidationError, msg=case["name"]):
                self.Key.create({"xpub": text})
            wizard = self._setup(text) if not text.startswith(("xprv", "tprv")) else None
            if wizard:
                with self.assertRaises(ValidationError, msg=case["name"]):
                    wizard.action_next()
        self.assertEqual(self.Key.sudo().search_count([]), 0)

    def test_private_key_never_reaches_a_log(self):
        records = []

        class Catcher(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = Catcher(logging.INFO)
        root = logging.getLogger()
        module_logger = logging.getLogger("odoo.addons.payment_bsv")
        old_levels = (root.level, module_logger.level)
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        module_logger.setLevel(logging.DEBUG)
        try:
            for private in (XPRV, TPRV):
                with self.assertRaises(ValidationError):
                    self.Key.create({"xpub": private})
                with self.assertRaises(ValidationError):
                    self.Setup.create({"xpub_input": private})
            self._confirm(XPUB0["extended_key"])
        finally:
            root.removeHandler(handler)
            root.setLevel(old_levels[0])
            module_logger.setLevel(old_levels[1])
        for message in records:
            for secret in (XPRV, TPRV, XPUB0["extended_key"]):
                self.assertNotIn(secret, message)


@tagged("post_install", "-at_install", "payment_bsv")
class TestKeyRules(KeyCase):

    def test_any_depth_is_accepted(self):
        other_depths = [
            c for c in CASES if c["kind"] == "wallet_key" and c["depth"] not in (0, 3)]
        self.assertEqual(len(other_depths), 4)
        for case in other_depths:
            key = self.Key.create({"xpub": case["extended_key"]})
            self.assertEqual((key.depth, key.network), (case["depth"], "main"), case["name"])
            wizard = self._setup(case["extended_key"])
            wizard.action_next()
            self.assertIn("<td>0/9</td>", wizard.addresses_preview)
        for case, depth in ((XPUB0, 0), (XPUB3, 3)):
            key = self.Key.create({"xpub": case["extended_key"]})
            self.assertEqual((key.depth, key.network), (depth, "main"))
        key = self.Key.create({"xpub": TPUB3["extended_key"]})
        self.assertEqual((key.depth, key.network), (3, "test"))
        self.assertEqual(len(key.fingerprint), 8)

    def test_display_name_shows_fingerprint_only(self):
        key = self.Key.create({"xpub": XPUB0["extended_key"]})
        self.assertEqual(key.display_name, "Key %s Main" % key.fingerprint[-6:])
        test_key = self.Key.create({"xpub": TPUB0["extended_key"]})
        self.assertEqual(test_key.display_name, "Key %s Test" % test_key.fingerprint[-6:])
        self.assertNotIn(XPUB0["extended_key"][:20], key.display_name)

    def test_key_cannot_be_changed_or_stored_twice(self):
        key = self.Key.create({"xpub": XPUB0["extended_key"]})
        with self.assertRaises(ValidationError):
            key.write({"xpub": XPUB3["extended_key"]})
        with self.assertRaises(ValidationError):
            self.Key.create({"xpub": XPUB0["extended_key"]})
        key.write({"xpub": XPUB0["extended_key"]})

    def test_counter_never_lowered(self):
        key = self.Key.create({"xpub": XPUB0["extended_key"], "next_index": 5})
        with self.assertRaises(ValidationError):
            key.write({"next_index": 4})
        key.write({"next_index": 6})
        self.assertEqual(key.next_index, 6)

    def test_key_address_helper(self):
        key = self.Key.create({"xpub": XPUB3["extended_key"]})
        self.assertEqual([key._bsv_address(i) for i in range(5)], receive_addresses(XPUB3, 5))


@tagged("post_install", "-at_install", "payment_bsv")
class TestKeySetupWizard(KeyCase):

    def setUp(self):
        super().setUp()
        self.provider.sudo().write({"is_live": False})
        self.chain = MockChain().install(self)

    def test_first_ten_addresses_are_shown(self):
        for case in (XPUB0, XPUB3, TPUB0, TPUB3):
            wizard = self._setup(case["extended_key"])
            action = wizard.action_next()
            self.assertEqual(action["res_id"], wizard.id)
            for address in receive_addresses(case, 10):
                self.assertIn(address, wizard.addresses_preview)
            self.assertNotIn(receive_addresses(case, 11)[10], wizard.addresses_preview)
            self.assertIn("Please check that your wallet is generating the same addresses as below.",
                          wizard.addresses_preview)
            self.assertIn("Key path", wizard.addresses_preview)
            for index in range(10):
                self.assertIn("<td>0/%d</td>" % index, wizard.addresses_preview)
            self.assertNotIn("<td>0/10</td>", wizard.addresses_preview)

    def test_confirm_turns_the_provider_on_for_the_network_of_the_key(self):
        # Published follows live: a main network key is live and published, a test network key
        # is in test mode and unpublished, for internal users to test.
        self._setup(XPUB0["extended_key"]).action_next()
        self._setup(TPUB0["extended_key"]).action_next()
        provider = self.provider.sudo()
        provider.write({"is_live": False, "is_published": False, "bsv_connection_status": "old"})
        self._confirm(TPUB0["extended_key"])
        self.assertEqual((provider.is_live, provider.is_published), (False, False))
        self.assertFalse(provider.bsv_connection_status)
        main_key = self._confirm(XPUB0["extended_key"])
        self.assertEqual(provider.bsv_key_id, main_key)
        self.assertEqual((provider.is_live, provider.is_published), (True, True))
        # A test network key on a live, published store takes the method off the public checkout.
        self._confirm(TPUB0["extended_key"])
        self.assertEqual(provider.bsv_key_id.network, "test")
        self.assertEqual((provider.is_live, provider.is_published), (False, False))

    def test_an_unpublished_test_provider_is_offered_to_internal_users_only(self):
        self._confirm(TPUB0["extended_key"])
        self.assertFalse(self.provider.sudo().is_published)
        rate_model = type(self.env["payment.bsv.rate"])
        portal = new_test_user(self.env, login="bsv_portal_unpublished", groups="base.group_portal")
        company = self.env.company
        with patch.object(rate_model, "currency_unquoted", return_value=False):
            internal = self.env["payment.provider"]._find_available_providers(
                company.id, self.env.user.partner_id.id, 10.0, currency_id=company.currency_id.id)
            public = self.env["payment.provider"].with_user(portal).sudo()._find_available_providers(
                company.id, portal.partner_id.id, 10.0, currency_id=company.currency_id.id)
        self.assertIn(self.provider, internal)
        self.assertNotIn(self.provider, public)

    def test_confirm_says_the_wallet_was_updated_and_starts_the_check_at_once(self):
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        cron.active = True
        triggers = self.env["ir.cron.trigger"].sudo()
        before = triggers.search([("cron_id", "=", cron.id)])
        wizard = self._setup(TPUB0["extended_key"])
        wizard.action_next()
        action = wizard.action_confirm()
        self.assertEqual(action["tag"], "display_notification")
        params = action["params"]
        self.assertEqual(params["title"], "Bitcoin SV")
        self.assertEqual(params["message"], "Wallet settings for BSV have been updated.")
        self.assertEqual(params["type"], "success")
        self.assertEqual(params["next"], {"type": "ir.actions.act_window_close"})
        added = triggers.search([("cron_id", "=", cron.id)]) - before
        self.assertEqual(len(added), 1)
        self.assertLessEqual(added.call_at, fields.Datetime.now())

    def test_confirm_confirms_with_no_tick_box_and_no_outside_call(self):
        self.assertNotIn("addresses_match", self.Setup._fields)
        wizard = self._setup(TPUB0["extended_key"])
        wizard.action_next()
        wizard.action_confirm()
        self.assertEqual(self.provider.sudo().bsv_key_id.network, "test")
        self.assertEqual(self.chain.calls, [])
        form = self.Setup.get_view()["arch"]
        self.assertRegex(form, r'name="action_confirm"[^>]*invisible="not addresses_preview"')

    def test_confirm_stores_the_key(self):
        key = self._confirm(TPUB0["extended_key"])
        self.assertTrue(key.confirmed)
        self.assertEqual(key.confirmed_by, self.env.user)
        self.assertTrue(key.confirmed_date)
        self.assertEqual(key.network, "test")
        self.assertEqual(key.next_index, 0)
        self.assertEqual(self.provider.sudo().bsv_key_id, key)
        self.assertFalse(self.Setup.search([("provider_id", "=", self.provider.id)]).xpub_input)

    def test_same_key_reuses_the_row(self):
        first = self._confirm(TPUB0["extended_key"])
        second = self._confirm(TPUB0["extended_key"])
        self.assertEqual(first, second)
        self.assertEqual(self.Key.sudo().search_count([]), 1)

    def test_setup_on_a_key_in_use_never_lowers_the_counter(self):
        key = self._confirm(TPUB0["extended_key"])
        key.write({"next_index": 30})
        self.chain.add_payment(receive_addresses(TPUB0)[4], TXID_A, 10)
        self._confirm(TPUB0["extended_key"])
        key.invalidate_recordset()
        self.assertEqual(key.next_index, 30)

    def test_a_key_with_payments_before_does_not_move_the_counter(self):
        self.chain.add_payment(receive_addresses(TPUB0)[7], TXID_A, 10)
        key = self._confirm(TPUB0["extended_key"])
        self.assertEqual(key.next_index, 0)
        self.assertEqual(self.chain.calls, [])

    def test_view_texts(self):
        form = self.env["payment.bsv.key.setup"].get_view()["arch"]
        buttons = etree.fromstring(form).xpath("//button[@name='action_next']")
        self.assertEqual([b.get("string") for b in buttons], ["Continue"])
        self.assertEqual(buttons[0].get("invisible"), "addresses_preview")
        self.assertNotIn('string="Next"', form)
        self.assertIn(
            'This key, also called "xpub", is used to generate individual destination addresses '
            "for your invoices.", form)
        self.assertNotIn("one live database", form)
        self.assertNotIn("neutralize", form)
        self.assertNotIn("history", form)
        self.assertRegex(form, r'name="xpub_input"[^>]*password="True"')


@tagged("post_install", "-at_install", "payment_bsv")
class TestNeutralize(KeyCase):

    def test_a_copy_loses_the_key_and_is_unpublished(self):
        MockChain().install(self)
        key = self._confirm(TPUB0["extended_key"])
        self.provider.sudo().write({
            "is_published": True, "bsv_connection_status": "\u2705 Connection Test Successful!"})
        self.assertEqual(self.provider.sudo().bsv_key_id, key)
        self.env.flush_all()
        with file_open("payment_bsv/data/neutralize.sql") as sql_file:
            self.env.cr.execute(sql_file.read())
        self.env.invalidate_all()
        self.assertFalse(self.provider.sudo().bsv_key_id)
        self.assertFalse(self.provider.is_published)
        self.assertFalse(self.provider.sudo().bsv_connection_status)
        self.assertTrue(self.Key.sudo().browse(key.id).exists())

    def test_an_update_keeps_the_check_switched_off(self):
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        cron.active = False
        self.env.flush_all()
        convert_file(self.env, "payment_bsv", "data/ir_cron_data.xml", None, mode="update",
                     kind="data")
        self.env.invalidate_all()
        self.assertFalse(self.env.ref("payment_bsv.ir_cron_bsv_check").active)

    def test_no_database_identity_is_kept(self):
        self.assertNotIn("confirmed_db_uuid", self.Key._fields)
        self.assertNotIn("confirmed_here", self.Key._fields)


@tagged("post_install", "-at_install", "payment_bsv")
class TestProviderEnableAndGates(KeyCase):

    def setUp(self):
        super().setUp()
        self.provider.sudo().write({"is_live": False})
        self.mock = MockChain().install(self)
        self.key = self._confirm(TPUB0["extended_key"])
        # A key set up some time ago: the scheduled check has had its first run.
        self.key.confirmed_date = fields.Datetime.now() - timedelta(hours=1)
        self.provider.sudo().is_published = False
        self.chain = self.env["payment.bsv.chain"].search([("network", "=", "test")])
        self.currency = self.env.company.currency_id
        self._make_healthy()

    def _make_healthy(self):
        now = fields.Datetime.now()
        self.chain.write({
            "synced": True, "floor_tripped": False, "last_ok_at": now,
            "last_ok_bsva": now, "last_ok_bitails": now, "last_cron_ok_at": now,
        })
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = True

    def _reason(self, with_rate=True):
        rate_model = type(self.env["payment.bsv.rate"])
        with patch.object(rate_model, "get_rate", create=True,
                          return_value=("1.5" if with_rate else None)):
            return self.provider._bsv_unavailable_reason(self.currency)

    def test_all_gates_pass(self):
        self.assertEqual(self._reason(), "")

    def test_each_gate_fails_alone(self):
        old = fields.Datetime.now() - timedelta(minutes=16)
        cases = [
            ("BSV is not fully synched", {"synced": False}),
            ("BSV is not fully synched", {"floor_tripped": True}),
            ("BSV is not fully synched", {"last_ok_at": old}),
            ("Connection failed", {"last_ok_bsva": old}),
            ("Connection failed", {"last_ok_bitails": False}),
            ("The payment check is not running.",
             {"last_cron_ok_at": fields.Datetime.now() - timedelta(minutes=11)}),
            ("The payment check is not running.", {"last_cron_ok_at": False}),
        ]
        for reason, values in cases:
            self._make_healthy()
            self.chain.write(values)
            self.assertEqual(self._reason(), reason, values)
        self._make_healthy()
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = False
        self.assertEqual(self._reason(), "The payment check is not running.")
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = True
        self.assertEqual(self._reason(with_rate=False), "Currency rate unavailable.")
        self.provider.sudo().bsv_key_id = False
        self.assertEqual(
            self._reason(),
            "Bitcoin SV has no wallet key yet. Set up a wallet key on the Bitcoin SV payment "
            "provider.")

    def test_on_the_main_network_any_two_of_the_three_services_are_enough(self):
        self._confirm(XPUB0["extended_key"])
        main = self.env["payment.bsv.chain"].search([("network", "=", "main")])
        now = fields.Datetime.now()
        old = now - timedelta(minutes=16)
        healthy = {"synced": True, "floor_tripped": False, "last_ok_at": now, "last_cron_ok_at": now,
                   "last_ok_bsva": now, "last_ok_bananablocks": now, "last_ok_bitails": now}
        for stale, reason in (
            (("bsva",), ""), (("bananablocks",), ""), (("bitails",), ""),
            (("bsva", "bananablocks"), "Connection failed"),
            (("bsva", "bitails"), "Connection failed"),
            (("bananablocks", "bitails"), "Connection failed"),
        ):
            main.write(dict(healthy, **{"last_ok_" + family: old for family in stale}))
            self.assertEqual(self._reason(), reason, stale)
        # The test network has two services: both are needed.
        self._confirm(TPUB0["extended_key"])
        self.key.confirmed_date = now - timedelta(hours=1)
        for family in ("bsva", "bitails"):
            self._make_healthy()
            self.chain.write({"last_ok_" + family: old})
            self.assertEqual(self._reason(), "Connection failed", family)

    def test_the_check_needs_a_finished_run_even_right_after_a_key_is_confirmed(self):
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        # The scheduler is on time: the job is due now.
        cron.nextcall = fields.Datetime.now()
        self._make_healthy()
        self.chain.last_cron_ok_at = False
        # Confirm asks for a run at once, but the check runs only once a run has finished.
        self._confirm(TPUB0["extended_key"])
        self.assertTrue(self.env["ir.cron.trigger"].sudo().search_count([("cron_id", "=", cron.id)]))
        self.assertEqual(self._reason(), "The payment check is not running.")
        self.chain.last_cron_ok_at = fields.Datetime.now()
        self.assertEqual(self._reason(), "")
        # A switched-off check never counts as running.
        cron.active = False
        self.assertEqual(self._reason(), "The payment check is not running.")

    def test_key_network_must_match_the_mode(self):
        self.assertEqual(self._reason(), "")
        self._confirm(XPUB0["extended_key"])
        self.provider.sudo().write({"is_live": False, "is_published": False})
        self.assertEqual(self._reason(), "The wallet key is for the other network.")
        self.provider.sudo().is_live = True
        self.assertNotEqual(self._reason(), "The wallet key is for the other network.")

    def test_a_missing_rate_service_hides_the_method(self):
        self.assertEqual(self.provider._bsv_unavailable_reason(self.currency), "")
        self.env["payment.bsv.rate"].search([]).unlink()
        self.mock.fail("coingecko", "timeout")
        self.mock.fail("bananablocks", "timeout")
        self.assertEqual(self.provider._bsv_unavailable_reason(self.currency),
                         "Currency rate unavailable.")

    def test_find_available_providers_hides_only_for_a_currency_without_a_rate(self):
        self.provider.sudo().is_published = True
        rate_model = type(self.env["payment.bsv.rate"])
        company = self.env.company
        partner = self.env.user.partner_id
        for rate in ("1.5", None):
            self._make_healthy()
            # The chain data being stale does not hide the method; only the rate does.
            self.chain.write({"synced": False})
            report = {}
            with patch.object(rate_model, "currency_unquoted", return_value=rate is None):
                found = self.env["payment.provider"]._find_available_providers(
                    company.id, partner.id, 10.0, currency_id=self.currency.id, report=report)
            self.assertEqual(self.provider in found, rate is not None)
            entry = report["providers"][self.provider]
            self.assertEqual(entry["available"], rate is not None)
            if rate is None:
                self.assertEqual(entry["reason"], "Currency rate unavailable.")

    def test_every_currency_is_supported_and_the_rate_check_decides(self):
        provider = self.provider.sudo()
        every = self.env["res.currency"].with_context(active_test=False).search([])
        self.assertEqual(provider._get_supported_currencies(), every)
        # What an install stores: no list, so no currency is left out.
        provider._compute_available_currency_ids()
        self.assertFalse(provider.available_currency_ids)
        # A currency activated after the install is offered; only the rate check can hide it.
        currency = self.env["res.currency"].with_context(active_test=False).search(
            [("active", "=", False)], limit=1)
        currency.active = True
        provider.is_published = True
        self._make_healthy()
        rate_model = type(self.env["payment.bsv.rate"])
        for unquoted in (False, True):
            report = {}
            with patch.object(rate_model, "currency_unquoted", return_value=unquoted):
                found = self.env["payment.provider"]._find_available_providers(
                    self.env.company.id, self.env.user.partner_id.id, 10.0,
                    currency_id=currency.id, report=report)
            self.assertEqual(self.provider in found, not unquoted)
            if unquoted:
                self.assertEqual(report["providers"][self.provider]["reason"],
                                 "Currency rate unavailable.")

    def test_the_report_reason_uses_the_translation_odoo_has(self):
        self.provider.sudo().is_published = True
        self._make_healthy()
        self.env["res.lang"]._activate_lang("fr_FR")
        rate_model = type(self.env["payment.bsv.rate"])
        report = {}
        with patch.object(rate_model, "currency_unquoted", return_value=True):
            self.env["payment.provider"].with_context(lang="fr_FR")._find_available_providers(
                self.env.company.id, self.env.user.partner_id.id, 10.0,
                currency_id=self.currency.id, report=report)
        # Odoo 20 translates this text itself: the .po entry is Odoo's own translation.
        text = "Currency rate unavailable."
        french = _read_translations("fr.po")[text]
        self.assertEqual(french, ODOO_AGREED["fr"][text])
        self.assertEqual(report["providers"][self.provider]["reason"], french)
        self.assertEqual(self._reason(with_rate=False),
                         "Currency rate unavailable.")

    def test_enable_rules(self):
        provider = self.provider.sudo()
        provider.is_published = True
        provider.is_published = False
        with self.assertRaises(ValidationError) as caught:
            provider.is_live = True  # a test network key cannot go live
        self.assertEqual(
            caught.exception.args[0],
            "You cannot set the provider to live mode until a main network wallet key is set up.")
        provider.bsv_key_id = False
        with self.assertRaises(ValidationError) as caught:
            provider.is_published = True
        self.assertEqual(
            caught.exception.args[0], "Provider Bitcoin SV is not properly configured.")

    def test_a_main_network_key_cannot_be_published_in_test_mode(self):
        provider = self.provider.sudo()
        key = self._confirm(XPUB0["extended_key"])
        self.assertEqual(provider.bsv_key_id, key)
        provider.write({"is_live": False, "is_published": False})
        with self.assertRaises(ValidationError) as caught:
            provider.is_published = True
        self.assertEqual(
            caught.exception.args[0],
            "You cannot set the provider to test mode while it uses a main network wallet key.")
        provider.is_live = True
        provider.is_published = True

    def test_no_database_copy_condition_in_the_enable_rule(self):
        self.env["ir.config_parameter"].sudo().set_str("database.uuid", "another-database")
        self.provider.sudo().is_published = True
        self.assertTrue(self.provider.is_published)

    def test_disconnect_clears_the_key_and_turns_the_provider_off(self):
        provider = self.provider.sudo()
        provider.is_published = True
        key = provider.bsv_key_id
        action = self.provider.action_bsv_disconnect()
        self.assertEqual(action["params"]["message"], "On-Chain payment for BSV has been removed.")
        self.assertEqual(action["params"]["title"], "Bitcoin SV")
        self.assertEqual(action["params"]["type"], "success")
        self.assertEqual(action["params"]["next"], {"type": "ir.actions.client", "tag": "reload"})
        self.assertFalse(provider.bsv_key_id)
        self.assertFalse(provider.is_published)
        self.assertFalse(provider.is_live)
        self.assertTrue(key.exists())

    def test_disconnect_needs_an_administrator(self):
        manager = self.env["res.users"].create({
            "name": "Manager", "login": "bsv_manager_disc",
            "group_ids": [(6, 0, [self.env.ref("account.group_account_manager").id])],
        })
        with self.assertRaises(AccessError):
            self.provider.with_user(manager).action_bsv_disconnect()

    def test_form_texts(self):
        form = self.env["payment.provider"].get_view(
            self.env.ref("payment.payment_provider_form").id)["arch"]
        for text in (
            "Choosing to accept an unconfirmed invoice can lead to double-spending and is strongly discouraged.",
            "Set up a wallet",
            "Replace wallet",
            "The current wallet will be replaced once you finish the setup of the new wallet. "
            "If you cancel the setup, the current wallet will stay active.",
            "The store won't be able to receive BSV onchain payments until a new wallet is set up.",
            "Once a wallet is set up, the module connects to:",
            "Blockchain services, to find and check payments: WhatsOnChain, BananaBlocks and "
            "Bitails. They receive the payment addresses, the transaction IDs and the refund "
            "addresses customers enter.",
            "The BSV Broadcaster of GorillaPool and of the BSV Association, for the double-spend "
            "check on the main network. It receives the payer's transaction.",
            "Price sources, to convert the order amount: CoinGecko, and BananaBlocks if CoinGecko "
            "does not answer. The request carries only the currency code, no order or customer "
            "details.",
        ):
            self.assertIn(text, form)
        # One wallet button at a time: set up while there is no key, replace once there is one.
        tree = etree.fromstring(form)
        set_up = tree.xpath("//button[@name='action_bsv_set_up_key'][@string='Set up a wallet']")
        replace = tree.xpath("//button[@name='action_bsv_set_up_key'][@string='Replace wallet']")
        self.assertEqual((len(set_up), len(replace)), (1, 1))
        self.assertEqual(set_up[0].get("invisible"), "bsv_key_id")
        self.assertFalse(set_up[0].get("confirm"))
        self.assertEqual(replace[0].get("invisible"), "not bsv_key_id")
        self.assertTrue(replace[0].get("confirm").startswith("The current wallet will be replaced"))
        self.assertNotIn("addresses in a row have no payment", form)
        # The yellow warning, no own mode boxes, no Bitcoin SV tab, no consent or alert fields.
        self.assertRegex(form, r'alert-warning[^>]*>\s*Choosing to accept an unconfirmed')
        for text in ("Test (test network)", "Live (main network)", "Powered by CoinGecko",
                     'name="bsv"', "bsv_consent", "bsv_alert_user_id", "bsv_alert_email",
                     "bsv_broadcaster_order"):
            self.assertNotIn(text, form)
        for name in ("Payments", "Refunds"):
            self.assertIn('string="%s"' % name, form)
        # The wallet sits in Odoo's Credentials group, with no heading of its own.
        self.assertNotIn('string="Wallet"', form)
        self.assertRegex(form, r'<field name="bsv_key_id"')
        self.assertNotIn('string="Rates"', form)
        self.assertNotIn("wallet key is set up", form)
        # The refund option has its label above it, so the long option text has the full width.
        self.assertRegex(form, r'<label for="bsv_refund_variant"[^>]*/>\s*<field name="bsv_refund_variant"[^>]*nolabel="1"')
        self.assertEqual(
            self.env["payment.provider"]._fields["bsv_monitoring_expiration"].string,
            "Payment invalid if transactions fails to confirm … minutes after invoice expiration")

    def test_set_up_button_opens_the_wizard(self):
        action = self.provider.action_bsv_set_up_key()
        self.assertEqual(action["res_model"], "payment.bsv.key.setup")
        self.assertEqual(action["context"]["default_provider_id"], self.provider.id)
        wizard = self.Setup.with_context(**action["context"]).create({})
        self.assertEqual(wizard.provider_id, self.provider)


@tagged("post_install", "-at_install", "payment_bsv")
class TestKeyProtection(KeyCase):

    def test_account_manager_cannot_read_the_key(self):
        key = self.Key.create({"xpub": XPUB0["extended_key"]})
        manager = self.env["res.users"].create({
            "name": "Manager", "login": "bsv_manager_test",
            "group_ids": [(6, 0, [self.env.ref("account.group_account_manager").id])],
        })
        with self.assertRaises(AccessError):
            key.with_user(manager).read(["xpub"])
        with self.assertRaises(AccessError):
            key.with_user(manager).read(["display_name"])
        with self.assertRaises(AccessError):
            self.Key.with_user(manager).create({"xpub": XPUB3["extended_key"]})
        provider = self.provider.sudo().with_user(manager)
        with self.assertRaises(AccessError):
            provider.read(["bsv_key_id"])
        with self.assertRaises(AccessError):
            self.env["payment.bsv.key.setup"].with_user(manager).create({})

