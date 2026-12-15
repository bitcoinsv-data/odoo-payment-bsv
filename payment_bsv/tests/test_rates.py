"""Rate sources in their fixed order, reuse and credit."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from .mock_chain import MockChain
from .test_key_setup import XPUB0


@tagged("post_install", "-at_install", "payment_bsv")
class TestRates(TransactionCase):

    def setUp(self):
        super().setUp()
        self.enterContext(self.registry_test_mode())
        self.mc = MockChain().install(self)
        self.Rate = self.env["payment.bsv.rate"]
        self.provider = self.env.ref("payment_bsv.payment_provider_bsv")
        self.provider.bsv_key_id = self.env["payment.bsv.key"].create({"xpub": XPUB0["extended_key"]})

    def info(self, currency="EUR"):
        return self.Rate.get_rate_info(self.provider, currency)

    def rate(self, currency="EUR"):
        return self.Rate.get_rate(self.provider, currency)

    # -- no outside call before a wallet key is set up -----------------------------------

    def test_no_wallet_key_no_rate_call(self):
        self.provider.bsv_key_id = False
        self.assertEqual(self.info(), (None, None, None))
        self.assertIsNone(self.rate())
        self.assertEqual(self.provider._bsv_gate_failed(self.env.company.currency_id, rate_only=True),
                         "")
        self.assertEqual(self.mc.calls, [])

    def test_checkout_lists_no_rate_call_before_the_wallet_key_is_set_up(self):
        self.provider.write({"bsv_key_id": False})
        found = self.env["payment.provider"]._find_available_providers(
            self.env.company.id, self.env.user.partner_id.id, 10.0,
            currency_id=self.env.company.currency_id.id)
        self.assertIn(self.provider, found)
        self.assertEqual(self.mc.calls, [])

    # -- fixed order -------------------------------------------------------------------

    def test_coingecko_is_asked_first(self):
        rate, source, fetched = self.info()
        self.assertEqual(rate, Decimal("50.00"))
        self.assertEqual(source, "coingecko")
        self.assertTrue(fetched)
        self.assertEqual([c[0] for c in self.mc.calls], ["coingecko"])
        self.assertIn("ids=bitcoin-cash-sv&vs_currencies=eur&precision=full", self.mc.calls[0][2])

    def test_rate_keeps_every_digit(self):
        self.mc.rates["coingecko"]["eur"] = "49.123456789012345678"
        self.assertEqual(self.rate(), Decimal("49.123456789012345678"))

    def test_coingecko_down_uses_bananablocks(self):
        for mode in ("timeout", "503", "500", "garbage"):
            self.mc.heal()
            self.env["payment.bsv.rate"].search([]).unlink()
            self.env["payment.bsv.service"].search([]).write({"blocked_until": False})
            self.mc.fail("coingecko", mode)
            rate, source, _ = self.info()
            self.assertEqual((rate, source), (Decimal("50.10"), "bananablocks"), mode)

    def test_429_pauses_the_service_for_the_time_in_retry_after(self):
        self.mc.fail("coingecko", "429")
        self.info("EUR")
        service = self.env.ref("payment_bsv.service_coingecko")
        self.assertTrue(service.blocked_until > fields.Datetime.now() + timedelta(seconds=50))
        calls = self.mc.count("coingecko")
        self.assertEqual(self.rate("GBP"), Decimal("42.4"))
        self.assertEqual(self.mc.count("coingecko"), calls)

    def test_no_rate_for_the_currency_asks_bananablocks(self):
        del self.mc.rates["coingecko"]["eur"]
        rate, source, _ = self.info()
        self.assertEqual((rate, source), (Decimal("50.10"), "bananablocks"))

    def test_no_rate_anywhere_hides_the_method(self):
        self.mc.fail("coingecko", "timeout")
        self.mc.fail("bananablocks", "timeout")
        self.assertEqual(self.info(), (None, None, None))
        self.assertIsNone(self.rate())
        self.assertFalse(self.provider._bsv_rate_available(self.env.company.currency_id))

    def test_whatsonchain_is_not_a_price_source(self):
        self.mc.fail("coingecko", "503")
        self.mc.fail("bananablocks", "503")
        self.assertIsNone(self.rate("USD"))
        self.assertEqual(self.mc.count("bsva", "/exchangerate"), 0)

    def test_bananablocks_knows_seven_currencies(self):
        self.mc.fail("coingecko", "503")
        self.assertEqual(self.rate("EUR"), Decimal("50.10"))
        self.assertIsNone(self.rate("CHF"))
        self.assertEqual(self.mc.count("bananablocks"), 1)

    def test_bananablocks_is_not_asked_for_a_currency_outside_its_list(self):
        bananablocks = self.env.ref("payment_bsv.service_bb_main")
        self.mc.fail("coingecko", "503")
        self.assertIsNone(self.rate("CHF"))
        bananablocks.invalidate_recordset()
        self.assertFalse(bananablocks.used_in_window)
        self.assertEqual(self.mc.count("bananablocks"), 0)

    def test_a_currency_no_source_quotes_is_remembered_for_60_seconds(self):
        self.assertTrue(self.Rate.currency_unquoted(self.provider, "CHF"))
        self.assertEqual((self.mc.count("coingecko"), self.mc.count("bananablocks")), (1, 0))
        self.assertTrue(self.Rate.currency_unquoted(self.provider, "CHF"))
        self.assertIsNone(self.rate("CHF"))
        self.assertEqual(self.mc.count("coingecko"), 1)
        row = self.Rate.search([("source", "=", "coingecko"), ("currency", "=", "CHF")])
        self.assertFalse(row.rate)
        later = fields.Datetime.now() + timedelta(seconds=61)
        self.mc.rates["coingecko"]["chf"] = "44.00"
        with patch.object(fields.Datetime, "now", staticmethod(lambda *args: later)):
            self.assertFalse(self.Rate.currency_unquoted(self.provider, "CHF"))
            self.assertEqual(self.rate("CHF"), Decimal("44.00"))
        self.assertEqual(self.mc.count("coingecko"), 2)

    def test_main_network_sources_are_used_in_test_mode(self):
        self.assertFalse(self.provider.is_live)
        self.mc.fail("coingecko", "503")
        self.assertTrue(self.rate())
        self.assertTrue(self.mc.calls[-1][2].startswith("https://bananablocks.com/api/v1/exchangerate"))

    def test_the_provider_has_no_rate_setting(self):
        for name in ("bsv_rate_primary", "bsv_rate_fallback", "bsv_rate_spread", "bsv_coingecko_key"):
            self.assertNotIn(name, self.provider._fields)
        arch = self.env["payment.provider"].get_view(
            self.env.ref("payment.payment_provider_form").id)["arch"]
        for name in ("bsv_rate_primary", "bsv_rate_fallback", "bsv_rate_spread", "bsv_coingecko_key"):
            self.assertNotIn(name, arch)

    def test_a_rate_of_zero_or_less_is_no_rate(self):
        self.mc.fail("bananablocks", "timeout")
        for value in ("0", "-1", "0.0"):
            self.env["payment.bsv.rate"].search([]).unlink()
            self.mc.rates["coingecko"]["eur"] = value
            self.assertIsNone(self.rate(), value)

    # -- reuse -------------------------------------------------------------------------

    def test_a_rate_is_reused_for_60_seconds(self):
        self.assertEqual(self.rate(), Decimal("50.00"))
        self.mc.rates["coingecko"]["eur"] = "60.00"
        self.assertEqual(self.rate(), Decimal("50.00"))
        self.assertEqual(self.mc.count("coingecko"), 1)
        row = self.Rate.search([("source", "=", "coingecko"), ("currency", "=", "EUR")])
        self.assertEqual(row.rate, "50.00")
        later = fields.Datetime.now() + timedelta(seconds=61)
        with patch.object(fields.Datetime, "now", staticmethod(lambda *args: later)):
            self.assertEqual(self.rate(), Decimal("60.00"))
        self.assertEqual(self.mc.count("coingecko"), 2)
        self.assertEqual(self.Rate.search_count(
            [("source", "=", "coingecko"), ("currency", "=", "EUR")]), 1)

    def test_a_second_ask_in_one_request_reads_the_row_the_first_one_stored(self):
        opened = []
        real = self.env.registry.cursor

        def cursor(*args, **kwargs):
            opened.append(1)
            return real(*args, **kwargs)

        with patch.object(self.env.registry, "cursor", cursor):
            first = self.info()
            stored = len(opened)
            second = self.info()
        self.assertEqual(self.mc.count("coingecko"), 1)
        self.assertEqual(first, second)
        # The reads go through their own cursors, not the request's snapshot.
        self.assertTrue(stored >= 2 and len(opened) > stored)

    def test_the_rate_time_is_when_the_rate_was_fetched(self):
        self.rate()
        row = self.Rate.search([("source", "=", "coingecko"), ("currency", "=", "EUR")])
        fetched = fields.Datetime.now() - timedelta(seconds=30)
        row.fetched_at = fetched
        rate, _source, rate_time = self.info()
        self.assertEqual(rate, Decimal("50.00"))
        self.assertEqual(rate_time, fetched)
        self.assertEqual(self.mc.count("coingecko"), 1)

    def test_each_currency_and_source_has_its_own_row(self):
        self.rate("EUR")
        self.rate("USD")
        self.assertEqual(self.Rate.search_count([("source", "=", "coingecko")]), 2)

    def test_the_rate_is_the_rate_of_the_source_with_no_spread(self):
        self.assertEqual(self.rate(), Decimal("50.00"))
        self.assertEqual(self.Rate.search([("currency", "=", "EUR")]).rate, "50.00")
        self.assertEqual(self.mc.count("coingecko"), 1)

    def test_old_rates_are_deleted(self):
        self.rate()
        self.Rate.search([]).fetched_at = fields.Datetime.now() - timedelta(days=2)
        self.assertEqual(self.Rate._gc_old_rates(), 1)
        self.assertFalse(self.Rate.search([]))

    # -- no key field --------------------------------------------------------------------

    def test_service_has_no_api_key_field(self):
        self.assertNotIn("api_key", self.env["payment.bsv.service"]._fields)

    # -- credit ------------------------------------------------------------------

    def test_credit_line_only_for_coingecko(self):
        Invoice = self.env["payment.bsv.invoice"]
        self.assertEqual(Invoice.new({"rate_source": "coingecko"}).rate_credit, "Powered by CoinGecko")
        self.assertFalse(Invoice.new({"rate_source": "bananablocks"}).rate_credit)
        self.assertFalse(Invoice.new({}).rate_credit)

