"""Focused unit tests of bsv_core for what the shared vectors do not cover.

Works inside Odoo and on its own:
    python -m unittest discover -s payment_bsv/tests -t payment_bsv/tests -p "test_core_*.py"
"""

import datetime
import json
import os
import re
import sys
import unittest
from decimal import Decimal

try:
    from .. import bsv_core  # inside Odoo
    from ..bsv_core import (address, amounts, bip32, broadcaster, errors, finality, lifecycle,
                            merkle, rates, services, tx)
except (ImportError, ValueError):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import bsv_core  # standalone, no Odoo
    from bsv_core import (address, amounts, bip32, broadcaster, errors, finality, lifecycle,
                          merkle, rates, services, tx)

try:
    from ._case import CoreCase
except ImportError:
    from _case import CoreCase

CORE_DIR = os.path.dirname(os.path.abspath(bsv_core.__file__))
TXID = "ab" * 32
ADDRESS = "1PMycacnJaSqwwJqjawXBErnLsZ7RkXUAs"
# BIP 32 test vector 1, master keys.
XPRV = ("xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2nRk4stbPy6cq3jPPqjiChkVvvNKmPGJxWUtg6LnF5kejMRNNU3"
        "TGtRBeJgk33yuGBxrMPHi")
XPUB = ("xpub661MyMwAqRbcFtXgS5sYJABqqG9YLmC4Q1Rdap9gSE8NqtwybGhePY2gZ29ESFjqJoCu1Rupje8YtGqsefD265"
        "TMg7usUDFdp6W1EGMcet8")


class FakeTransport(object):
    """Answers each call with the next scripted reply and records the calls."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, method, url, headers, body, connect_timeout, read_timeout, max_bytes):
        self.calls.append(dict(method=method, url=url, headers=headers, body=body,
                               connect_timeout=connect_timeout, read_timeout=read_timeout,
                               max_bytes=max_bytes))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, headers_out, body_out = reply
        if isinstance(body_out, (dict, list)):
            body_out = json.dumps(body_out)
        if isinstance(body_out, str):
            body_out = body_out.encode("utf-8")
        return status, dict((k.lower(), v) for k, v in headers_out.items()), body_out


def ok(body, headers=None):
    return (200, headers or {}, body)


class TestCoreRules(CoreCase):
    def test_no_odoo_and_no_new_python(self):
        banned = re.compile(r"^\s*(import|from)\s+(odoo|tomllib)\b|except\*|typing\.Self|"
                            r"\bStrEnum\b|^\s*type\s+\w+\s*=", re.M)
        for root, _, files in os.walk(CORE_DIR):
            for name in files:
                if name.endswith(".py"):
                    path = os.path.join(root, name)
                    with open(path, "r", encoding="utf-8") as handle:
                        text = handle.read()
                    self.assertIsNone(banned.search(text), path)
                    self.assertNotIn("\r", text, path)

    def test_core_version(self):
        self.assertEqual(bsv_core.CORE_VERSION, "1.0.0")


class TestErrors(CoreCase):
    def test_hierarchy(self):
        for name in ("BadKey", "ParseError", "TooLarge", "ProofError", "HeaderError", "ServiceError"):
            self.assertTrue(issubclass(getattr(errors, name), errors.CoreError), name)
        self.assertTrue(issubclass(errors.PrivateKeyRefused, errors.BadKey))

    def test_service_error_fields(self):
        exc = errors.ServiceError(429, 7)
        self.assertEqual((exc.status, exc.retry_after), (429, 7))
        down = errors.ServiceError(0, None)
        self.assertEqual((down.status, down.retry_after), (0, None))
        self.assertIn("did not answer", str(down))

    def test_header_error_floor_flag(self):
        self.assertTrue(errors.HeaderError("x", "absolute_floor").is_floor)
        self.assertTrue(errors.HeaderError("x", "relative_floor").is_floor)
        self.assertFalse(errors.HeaderError("x", "pow").is_floor)


class TestNoKeyMaterial(CoreCase):
    def leaks(self, secret, exc):
        parts = [str(exc), repr(exc), exc.message, str(exc.reason)] + [str(a) for a in exc.args]
        context = exc.__context__
        while context is not None:
            parts += [str(context), repr(context)]
            context = context.__context__
        text = " ".join(parts)
        for start in range(0, len(secret) - 11):
            if secret[start:start + 12] in text:
                return True
        return False

    def test_private_key_refused_message(self):
        for secret in (XPRV, XPRV.replace("xprv", "tprv", 1), XPRV[:-1] + "x"):
            with self.assertRaises(errors.PrivateKeyRefused) as ctx:
                bip32.parse(secret)
            self.assertFalse(self.leaks(secret, ctx.exception))
            self.assertIn("private key", ctx.exception.message.lower())

    def test_bad_key_messages_do_not_echo(self):
        for secret in (XPUB[:-1] + "x", XPUB + "1", "xpub" + "1" * 70):
            with self.assertRaises(errors.BadKey) as ctx:
                bip32.parse(secret)
            self.assertFalse(self.leaks(secret, ctx.exception))

    def test_public_key_parses(self):
        key = bip32.parse(XPUB)
        self.assertEqual((key.network, key.depth), ("main", 0))
        self.assertEqual(bip32.fingerprint(key).hex(), "3442193e")

    def test_hardened_index_refused(self):
        key = bip32.parse(XPUB)
        with self.assertRaises(errors.BadKey):
            bip32.ckd_pub(key, 2 ** 31)


class TestTransportLimits(CoreCase):
    def client(self, cls, *replies):
        transport = FakeTransport(*replies)
        return cls(transport, "https://example.test/base/"), transport

    def test_limits_and_timeouts_are_passed(self):
        client, transport = self.client(services.WhatsOnChain, ok({
            "blocks": 5, "bestblockhash": TXID}), ok("00" * 10), ok([]))
        client.chain_info()
        client.raw_tx(TXID)
        call = transport.calls[0]
        self.assertEqual((call["max_bytes"], call["connect_timeout"], call["read_timeout"]),
                         (2000000, 5, 10))
        self.assertEqual(call["url"], "https://example.test/base/chain/info")
        self.assertEqual(transport.calls[1]["max_bytes"], 2000002)
        self.assertEqual(transport.calls[1]["url"], "https://example.test/base/tx/%s/hex" % TXID)

    def test_header_range_limit(self):
        client, transport = self.client(services.BananaBlocks, ok(b"\x00" * 160))
        got = client.headers(10, 11)
        self.assertEqual([len(h) for h in got], [80, 80])
        self.assertEqual(transport.calls[0]["max_bytes"], 161280)
        self.assertTrue(transport.calls[0]["url"].endswith("/block/headers/10-11"))
        with self.assertRaises(errors.CoreError):
            client.headers(0, 2016)

    def test_header_answer_must_be_whole_headers(self):
        client, _ = self.client(services.BananaBlocks, ok(b"\x00" * 81))
        with self.assertRaises(errors.ParseError):
            client.headers(1, 1)

    def test_too_large_from_transport_propagates(self):
        client, _ = self.client(services.WhatsOnChain, errors.TooLarge("big", "too large"))
        with self.assertRaises(errors.TooLarge):
            client.raw_tx(TXID)

    def test_413_is_too_large(self):
        client, _ = self.client(services.BananaBlocks, (413, {}, b""))
        with self.assertRaises(errors.TooLarge):
            client.raw_tx(TXID)

    def test_connection_failure_propagates(self):
        client, _ = self.client(services.Bitails, errors.ServiceError(0, None))
        with self.assertRaises(errors.ServiceError) as ctx:
            client.tip()
        self.assertEqual(ctx.exception.status, 0)

    def test_retry_after_is_read(self):
        client, _ = self.client(services.WhatsOnChain, (429, {"Retry-After": "7"}, b"busy"),
                                (503, {}, b""), (500, {}, b""))
        with self.assertRaises(errors.ServiceError) as ctx:
            client.chain_info()
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (429, 7))
        with self.assertRaises(errors.ServiceError) as ctx:
            client.chain_info()
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (503, 60))
        with self.assertRaises(errors.ServiceError) as ctx:
            client.chain_info()
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (500, None))

    def test_not_json_is_parse_error(self):
        client, _ = self.client(services.WhatsOnChain, ok("<html>"))
        with self.assertRaises(errors.ParseError):
            client.chain_info()

    def test_raw_tx_must_be_hex(self):
        client, _ = self.client(services.WhatsOnChain, ok("not hex"))
        with self.assertRaises(errors.ParseError):
            client.raw_tx(TXID)

    def test_bad_txid_never_reaches_the_network(self):
        client, transport = self.client(services.WhatsOnChain)
        for bad in ("zz", "../etc", TXID + "00", None):
            with self.assertRaises(errors.CoreError):
                client.raw_tx(bad)
        self.assertEqual(transport.calls, [])

    def test_api_key_headers(self):
        for cls, name in ((services.WhatsOnChain, "Authorization"),
                          (services.BananaBlocks, "X-API-Key"),
                          (services.Bitails, "apikey"),
                          (services.CoinGecko, "x-cg-demo-api-key")):
            transport = FakeTransport(ok({"blocks": 1, "bestblockhash": TXID}))
            client = cls(transport, "https://x.test", api_key="secret-key")
            try:
                client._get_json("/x")
            except errors.CoreError:
                pass
            self.assertEqual(transport.calls[0]["headers"][name], "secret-key")
            client = cls(FakeTransport(), "https://x.test")
            self.assertNotIn(name, client._headers())

    def test_proof_404_is_none_and_list_is_unwrapped(self):
        client, _ = self.client(services.BananaBlocks, (404, {}, b'{"error": "x"}'))
        self.assertIsNone(client.tsc_proof(TXID))
        client, _ = self.client(services.WhatsOnChain, ok([{"index": 1}]))
        self.assertEqual(client.tsc_proof(TXID), {"index": 1})


class TestServiceAnswers(CoreCase):
    def test_bulk_history(self):
        body = [{"address": ADDRESS,
                 "confirmed": {"result": [{"tx_hash": TXID, "height": 7}], "error": ""},
                 "unconfirmed": {"result": [{"tx_hash": "cd" * 32}], "error": ""}}]
        transport = FakeTransport(ok(body))
        got = services.WhatsOnChain(transport, "https://w.test").address_history([ADDRESS])
        self.assertEqual(got[ADDRESS]["confirmed"], [{"txid": TXID, "height": 7}])
        self.assertEqual(got[ADDRESS]["unconfirmed"], ["cd" * 32])
        self.assertTrue(got[ADDRESS]["unconfirmed_reliable"])
        sent = json.loads(transport.calls[0]["body"].decode("utf-8"))
        self.assertEqual(sent, {"addresses": [ADDRESS]})
        self.assertEqual(transport.calls[0]["method"], "POST")

    def test_bulk_history_limits(self):
        client = services.WhatsOnChain(FakeTransport(), "https://w.test")
        with self.assertRaises(errors.CoreError):
            client.address_history([ADDRESS] * 21)
        with self.assertRaises(errors.CoreError):
            client.address_history([])

    def test_bananablocks_unreliable_header_and_errors(self):
        body = [{"address": ADDRESS, "confirmed": {"result": [], "error": ""},
                 "unconfirmed": {"result": [{"tx_hash": TXID}], "error": ""}}]
        client = services.BananaBlocks(
            FakeTransport(ok(body, {"X-BB-Unconfirmed-Reliable": "false"})), "https://b.test")
        self.assertFalse(client.address_history([ADDRESS])[ADDRESS]["unconfirmed_reliable"])
        body[0]["unconfirmed"]["error"] = "truncated"
        client = services.BananaBlocks(FakeTransport(ok(body)), "https://b.test")
        got = client.address_history([ADDRESS])[ADDRESS]
        self.assertFalse(got["unconfirmed_reliable"])
        self.assertEqual(got["unconfirmed_error"], "truncated")

    def test_page_token_sets_next_page(self):
        body = [{"address": ADDRESS, "confirmed": {"result": [], "nextPageToken": "t"},
                 "unconfirmed": {"result": []}}]
        got = services.WhatsOnChain(FakeTransport(ok(body)), "https://w.test").address_history([ADDRESS])
        self.assertTrue(got[ADDRESS]["next_page"])

    def test_bitails(self):
        transport = FakeTransport(
            ok({"hash": TXID, "height": 12}),
            ok({"header": "00" * 80}),
            ok([{"address": ADDRESS, "histories": [
                {"txid": TXID, "blockheight": 9}, {"txid": "cd" * 32, "blockheight": None}]}]),
            ok({"status": "mempool"}), (404, {}, b""), ok({"status": "Not Found"}),
            ok({"status": "confirmed", "blockheight": 3, "blockhash": TXID}))
        client = services.Bitails(transport, "https://t.test")
        self.assertEqual(client.tip(), {"height": 12, "hash": TXID})
        self.assertEqual(len(client.header_by_height(5)), 80)
        self.assertEqual(client.address_history(ADDRESS)["confirmed"], [{"txid": TXID, "height": 9}])
        self.assertEqual(client.tx_status(TXID)["status"], "mempool")
        self.assertEqual(client.tx_status(TXID)["status"], "not_found")
        self.assertEqual(client.tx_status(TXID)["status"], "not_found")
        confirmed = client.tx_status(TXID)
        self.assertEqual((confirmed["status"], confirmed["block_height"]), ("confirmed", 3))

    def test_rate_clients(self):
        bb = services.BananaBlocks(FakeTransport(ok({"rate": 20.25})), "https://b.test")
        self.assertEqual(bb.exchange_rate("eur"), Decimal("20.25"))
        self.assertIsNone(services.BananaBlocks(FakeTransport(), "https://b.test").exchange_rate("chf"))
        transport = FakeTransport(ok('{"bitcoin-cash-sv": {"eur": 19.123456789012345}}'))
        cg = services.CoinGecko(transport, "https://api.test/v3", api_key="k")
        self.assertEqual(cg.exchange_rate("EUR"), Decimal("19.123456789012345"))
        self.assertEqual(transport.calls[0]["url"],
                         "https://api.test/v3/simple/price?ids=bitcoin-cash-sv&vs_currencies=eur&precision=full")
        with self.assertRaises(errors.CoreError):
            cg.exchange_rate("eur&x=1")


class TestAddressCheckAnswers(CoreCase):
    """The address check at checkout: any listed transaction means used."""

    OTHER = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
    LISTED_CONFIRMED = {"result": [{"tx_hash": TXID, "height": 9}], "error": ""}
    LISTED_UNCONFIRMED = {"result": [{"tx_hash": TXID}], "error": ""}

    @staticmethod
    def entry(confirmed=None, unconfirmed=None, address=ADDRESS):
        empty = {"result": [], "error": ""}
        return {"address": address, "confirmed": empty if confirmed is None else confirmed,
                "unconfirmed": empty if unconfirmed is None else unconfirmed}

    def used(self, body, headers=None, client_class=services.BananaBlocks):
        client = client_class(FakeTransport(ok(body, headers)), "https://x.test")
        return client.address_used([ADDRESS]).get(ADDRESS)

    def test_a_listed_transaction_in_either_half_means_used_whatever_the_error_says(self):
        cases = [
            self.entry(confirmed=self.LISTED_CONFIRMED),
            self.entry(unconfirmed=self.LISTED_UNCONFIRMED),
            self.entry(confirmed=dict(self.LISTED_CONFIRMED, error="internal error")),
            self.entry(unconfirmed=dict(self.LISTED_UNCONFIRMED, error="truncated")),
            self.entry(unconfirmed=dict(self.LISTED_UNCONFIRMED,
                                        error="unconfirmed balance unavailable")),
            self.entry(confirmed=self.LISTED_CONFIRMED, unconfirmed={"error": "internal error"}),
            self.entry(confirmed={"result": [{"tx_hash": TXID, "height": 9.0}], "error": ""}),
            dict(self.entry(unconfirmed=self.LISTED_UNCONFIRMED), error="something"),
        ]
        for client_class in (services.WhatsOnChain, services.BananaBlocks):
            for item in cases:
                with self.subTest(client=client_class.__name__, entry=item):
                    self.assertIs(self.used([item], None, client_class), True)
        # The mirror's flag that it cannot vouch for its mempool half hides nothing it lists.
        flag = {"X-BB-Unconfirmed-Reliable": "false"}
        for item in (self.entry(confirmed=self.LISTED_CONFIRMED),
                     self.entry(unconfirmed=self.LISTED_UNCONFIRMED)):
            self.assertIs(self.used([item], flag), True)

    def test_two_complete_empty_halves_mean_unused(self):
        for item in (
                self.entry(),
                self.entry(confirmed={"error": "Not Found"}),
                self.entry(confirmed={"error": "Not Found"}, unconfirmed={"error": " not found "})):
            with self.subTest(entry=item):
                self.assertIs(self.used([item]), False)
                self.assertIs(self.used([item], None, services.WhatsOnChain), False)

    def test_an_answer_that_proves_neither_decides_nothing(self):
        listed = self.entry(confirmed=self.LISTED_CONFIRMED)
        cases = [
            ("a mempool half that cannot be vouched for", [self.entry()],
             {"X-BB-Unconfirmed-Reliable": "false"}),
            ("an error with nothing listed",
             [self.entry(confirmed={"result": [], "error": "internal error"})], None),
            ("a truncated empty half", [self.entry(unconfirmed={"result": [], "error": "truncated"})],
             None),
            ("a missing half", [{"address": ADDRESS, "confirmed": {"result": [], "error": ""}}], None),
            ("an entry that is not a transaction",
             [self.entry(confirmed={"result": [{"tx_hash": "zz", "height": 5}], "error": ""})], None),
            ("a confirmed entry without a height",
             [self.entry(confirmed={"result": [{"tx_hash": TXID}], "error": ""})], None),
            ("a confirmed entry at height 0",
             [self.entry(confirmed={"result": [{"tx_hash": TXID, "height": 0}], "error": ""})], None),
            ("a result that is not a list", [self.entry(confirmed={"result": "x", "error": ""})], None),
            ("no entry for the address", [], None),
            ("an entry for another address", [self.entry(confirmed=self.LISTED_CONFIRMED,
                                                         address=self.OTHER)], None),
            ("the address listed twice", [listed, self.entry()], None),
        ]
        for name, body, headers in cases:
            with self.subTest(name):
                self.assertIsNone(self.used(body, headers))
        for body in ({"error": "something"}, "Not Found"):
            with self.subTest(body=body), self.assertRaises(errors.ParseError):
                self.used(body)

    def test_one_bulk_call_asks_about_up_to_twenty_addresses(self):
        transport = FakeTransport(ok([self.entry()]))
        services.WhatsOnChain(transport, "https://w.test").address_used([ADDRESS])
        self.assertEqual(transport.calls[0]["method"], "POST")
        self.assertEqual(transport.calls[0]["url"], "https://w.test/addresses/history/all")
        self.assertEqual(json.loads(transport.calls[0]["body"].decode("utf-8")),
                         {"addresses": [ADDRESS]})
        transport = FakeTransport(ok([self.entry()]))
        services.BananaBlocks(transport, "https://b.test").address_used([ADDRESS])
        self.assertEqual(transport.calls[0]["url"], "https://b.test/bsv/main/addresses/history/all")
        client = services.WhatsOnChain(FakeTransport(), "https://w.test")
        with self.assertRaises(errors.CoreError):
            client.address_used([ADDRESS] * 21)
        with self.assertRaises(errors.CoreError):
            client.address_used([])

    def test_bitails_reads_one_address_with_a_limit_of_one(self):
        transport = FakeTransport(ok([{"address": ADDRESS, "scripthash": "x",
                                       "histories": [{"txid": TXID, "blockheight": 9}]}]))
        self.assertIs(services.Bitails(transport, "https://t.test").address_used(ADDRESS), True)
        self.assertEqual(transport.calls[0]["method"], "GET")
        self.assertEqual(transport.calls[0]["url"],
                         "https://t.test/address/%s/history?limit=1" % ADDRESS)

    def test_bitails_counts_an_entry_without_a_block_height(self):
        for item in ({"txid": TXID}, {"txid": TXID, "blockheight": None},
                     {"txid": TXID, "blockheight": 0}):
            with self.subTest(entry=item):
                body = [{"address": ADDRESS, "histories": [item]}]
                client = services.Bitails(FakeTransport(ok(body)), "https://t.test")
                self.assertIs(client.address_used(ADDRESS), True)

    def test_bitails_answers(self):
        verdict = services.bitails_history_verdict
        cases = [
            ([{"address": ADDRESS, "scripthash": "x", "histories": []}], False),
            ([], False),
            ({"address": ADDRESS, "histories": [{"txid": TXID}]}, True),
            ([{"histories": [{"txid": TXID}]}], True),
            ([{"address": self.OTHER, "histories": [{"txid": TXID}]}], None),
            ([{"address": None, "histories": []}], None),
            ([{"address": ADDRESS, "histories": [{"txid": 5}]}], None),
            ([{"address": ADDRESS}], None),
            ([None], None),
            ("text", None),
            (None, None),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertIs(verdict(body, ADDRESS), expected)
        client = services.Bitails(FakeTransport((404, {}, b"")), "https://t.test")
        self.assertIs(client.address_used(ADDRESS), False)
        client = services.Bitails(FakeTransport(ok("not json")), "https://t.test")
        with self.assertRaises(errors.ParseError):
            client.address_used(ADDRESS)


class TestRates(CoreCase):
    def test_parsers(self):
        self.assertIsNone(rates.parse_coingecko('{"bitcoin-cash-sv": {"usd": 1}}', "eur"))
        self.assertIsNone(rates.parse_coingecko('{}', "eur"))
        self.assertEqual(rates.parse_coingecko('{"bitcoin-cash-sv": {"eur": 3}}', "EUR"), Decimal(3))
        self.assertIsNone(rates.parse_bananablocks('{"rate": 2}', "CHF"))
        for bad in ('{"rate": 0}', '{"rate": -1}', '{"rate": "x"}', '{"rate": true}',
                    '{"rate": null}', '[]', "nope"):
            with self.assertRaises(errors.ParseError, msg=bad):
                rates.parse_bananablocks(bad, "eur")

    def test_rate_keeps_full_precision(self):
        got = rates.parse_bananablocks('{"rate": 20.123456789012345678}', "eur")
        self.assertEqual(got, Decimal("20.123456789012345678"))


class TestAmounts(CoreCase):
    def test_floats_are_refused(self):
        with self.assertRaises(errors.CoreError):
            amounts.sats_for(10.5, Decimal("50"))
        with self.assertRaises(errors.CoreError):
            amounts.sats_for(Decimal("10"), 0.5)

    def test_bad_rate_and_tolerance(self):
        for rate in (Decimal(0), Decimal(-1)):
            with self.assertRaises(errors.CoreError):
                amounts.sats_for(Decimal(1), rate)
        with self.assertRaises(errors.CoreError):
            amounts.threshold_sats(Decimal(1), Decimal(1), Decimal(101))

    def test_minimum_one_satoshi(self):
        self.assertEqual(amounts.sats_for(Decimal("0.00"), Decimal("50")), 1)
        self.assertEqual(amounts.threshold_sats(Decimal("10"), Decimal("50"), Decimal(100)), 1)

    def test_deduction_half_even(self):
        self.assertEqual(amounts.apply_deduction(5, 50), 2)
        self.assertEqual(amounts.apply_deduction(7, 50), 4)
        self.assertEqual(amounts.apply_deduction(100000000, 0), 100000000)
        self.assertEqual(amounts.apply_deduction(100000000, Decimal("2.5")), 97500000)
        self.assertEqual(amounts.apply_deduction(100, 100), 0)
        for bad in (-1, 101):
            with self.assertRaises(errors.CoreError):
                amounts.apply_deduction(100, bad)

    def test_fiat_value_and_current_rate(self):
        self.assertEqual(amounts.fiat_value(100000000, Decimal("49"), 2), Decimal("49.00"))
        self.assertEqual(str(amounts.fiat_value(1, Decimal("49"), 2)), "0.00")
        # 0.125 rounds to 0.12 (half to even), 0.135 to 0.14.
        self.assertEqual(amounts.fiat_value(12500000, Decimal("1"), 2), Decimal("0.12"))
        self.assertEqual(amounts.fiat_value(13500000, Decimal("1"), 2), Decimal("0.14"))
        self.assertEqual(amounts.fiat_value(500, Decimal("1"), 0), Decimal("0"))
        self.assertEqual(amounts.sats_at_current_rate(Decimal("1.00"), Decimal("200000000")), 0)
        self.assertEqual(amounts.sats_at_current_rate(Decimal("3"), Decimal("200000000")), 2)
        self.assertEqual(amounts.sats_at_current_rate(Decimal("1"), Decimal("200000000")), 0)
        self.assertEqual(amounts.sats_at_current_rate(Decimal("5"), Decimal("200000000")), 2)

    def test_bsv_to_sats(self):
        self.assertEqual(amounts.bsv_to_sats("1.5"), 150000000)
        self.assertEqual(amounts.bsv_to_sats(Decimal("0.00000001")), 1)
        self.assertIsNone(amounts.bsv_to_sats("0.000000001"))

    def test_outcome(self):
        self.assertEqual(amounts.outcome(0, 10, 9), "unpaid")
        self.assertEqual(amounts.outcome(8, 10, 9), "paid_partial")
        self.assertEqual(amounts.outcome(9, 10, 9), "paid")
        self.assertEqual(amounts.outcome(10, 10, 9), "paid")
        self.assertEqual(amounts.outcome(11, 10, 9), "paid_over")


class TestCoreFixes(CoreCase):
    """Hostile or malformed answers must end in a core error, never another exception."""

    DEEP = b"[" * 100000

    def test_deeply_nested_json_is_a_parse_error(self):
        with self.assertRaises(errors.ParseError):
            services.parse_json(self.DEEP)
        with self.assertRaises(errors.ParseError):
            rates.parse_coingecko(self.DEEP, "eur")
        with self.assertRaises(errors.ParseError):
            rates.parse_bananablocks(self.DEEP, "eur")
        with self.assertRaises(errors.ParseError):
            merkle.parse_proof(self.DEEP)
        with self.assertRaises(errors.ParseError):
            services.WhatsOnChain(FakeTransport(ok(self.DEEP)), "https://w.test").chain_info()
        reply = broadcaster.submit_ef(FakeTransport((202, {}, self.DEEP)), "https://a.test", "00")
        self.assertEqual(reply.body, {})

    def test_history_reliability(self):
        def run(cls, body, headers=None):
            return cls(FakeTransport(ok(body, headers)), "https://x.test").address_history([ADDRESS])[ADDRESS]
        good = {"address": ADDRESS, "confirmed": {"result": [], "error": ""},
                "unconfirmed": {"result": [], "error": ""}}
        self.assertTrue(run(services.WhatsOnChain, [good])["unconfirmed_reliable"])
        self.assertTrue(run(services.WhatsOnChain, [good])["answered"])
        failed = {"address": ADDRESS, "error": "address lookup failed"}
        for body in ([failed], []):
            got = run(services.WhatsOnChain, body)
            self.assertFalse(got["answered"])
            self.assertFalse(got["unconfirmed_reliable"])
        only_confirmed = {"address": ADDRESS, "confirmed": {"result": []}}
        self.assertFalse(run(services.BananaBlocks, [only_confirmed])["unconfirmed_reliable"])
        got = run(services.BananaBlocks, [good], {"X-BB-Unconfirmed-Reliable": "false"})
        self.assertFalse(got["unconfirmed_reliable"])

    def test_history_result_must_be_a_list(self):
        for bad in (5, True, 1.5, "x", {}):
            body = [{"address": ADDRESS, "confirmed": {"result": bad},
                     "unconfirmed": {"result": []}}]
            with self.assertRaises(errors.ParseError, msg=repr(bad)):
                services.WhatsOnChain(FakeTransport(ok(body)), "https://w.test").address_history([ADDRESS])

    def test_bitails_history_needs_a_history_list(self):
        for body in ({"statusCode": 500, "message": "Internal error"}, {}):
            with self.assertRaises(errors.ParseError):
                services.Bitails(FakeTransport(ok(body)), "https://t.test").address_history(ADDRESS)
        got = services.Bitails(FakeTransport(ok({"histories": []})), "https://t.test").address_history(ADDRESS)
        self.assertEqual(got["confirmed"], [])

    def test_bitails_tx_status_checks_height_and_hash(self):
        for body in ({"status": "confirmed", "blockheight": "742364", "blockhash": TXID},
                     {"status": "confirmed", "blockheight": -5, "blockhash": TXID},
                     {"status": "confirmed", "blockheight": 5, "blockhash": {"x": 1}},
                     {"status": "confirmed", "blockheight": 5, "blockhash": "zz"},
                     {"status": "confirmed"}):
            with self.assertRaises(errors.ParseError, msg=repr(body)):
                services.Bitails(FakeTransport(ok(body)), "https://t.test").tx_status(TXID)

    def test_huge_exponents_are_refused(self):
        for text in ('{"bitcoin-cash-sv": {"eur": 1e1000000}}',
                     '{"bitcoin-cash-sv": {"eur": 1e999999999}}',
                     '{"bitcoin-cash-sv": {"eur": 1e-1000000}}'):
            with self.assertRaises(errors.ParseError):
                rates.parse_coingecko(text, "eur")
        with self.assertRaises(errors.CoreError):
            amounts.bsv_to_sats("1e999999999")
        with self.assertRaises(errors.CoreError):
            amounts.sats_for(Decimal("1E+500000"), Decimal(1))
        with self.assertRaises(errors.CoreError):
            amounts.sats_for(Decimal(1), "1e-999999999")

    def test_bananablocks_answer_in_another_currency_is_no_rate(self):
        self.assertIsNone(rates.parse_bananablocks('{"currency": "USD", "rate": 30.12}', "jpy"))
        self.assertEqual(rates.parse_bananablocks('{"currency": "jpy", "rate": 30.12}', "JPY"),
                         Decimal("30.12"))
        client = services.BananaBlocks(FakeTransport(ok({"currency": "USD", "rate": 30})), "https://b.test")
        self.assertIsNone(client.exchange_rate("JPY"))

    def test_broadcaster_status_of_wrong_type_is_pending(self):
        for status in ([], {}, ["MINED"], 5):
            reply = broadcaster.Reply("GET", 200, {}, {"txStatus": status})
            self.assertEqual(broadcaster.verdict(reply).double_spend_state, "pending")

    def test_answer_size_is_checked_by_the_client(self):
        client = services.WhatsOnChain(FakeTransport(ok(b" " * 3000000)), "https://w.test")
        with self.assertRaises(errors.TooLarge):
            client.chain_info()
        client = services.BananaBlocks(FakeTransport(ok(b"\x00" * 80 * 30)), "https://b.test")
        with self.assertRaises(errors.ParseError):
            client.headers(0, 9)

    def test_long_base58_text_is_refused_early(self):
        long_text = "1" * 500000
        with self.assertRaises(errors.ParseError) as ctx:
            address.parse_address(long_text, "main")
        self.assertEqual(ctx.exception.reason, "bad length")
        with self.assertRaises(errors.ParseError):
            address.script_for_address(long_text)
        with self.assertRaises(errors.BadKey) as ctx:
            bip32.parse("z" * 500000)
        self.assertEqual(ctx.exception.reason, "bad length")


class TestBroadcasterRequests(CoreCase):
    def test_submit_and_status(self):
        transport = FakeTransport((202, {"Retry-After": "5"}, {"txStatus": "SEEN_ON_NETWORK"}),
                                  (200, {}, "not json"), (200, {}, {"fee": 1}), (500, {}, b""))
        reply = broadcaster.submit_ef(transport, "https://arc.test/", "00ef")
        call = transport.calls[0]
        self.assertEqual((call["method"], call["url"], call["body"]),
                         ("POST", "https://arc.test/tx", b"00ef"))
        self.assertEqual(call["headers"]["Content-Type"], "text/plain")
        self.assertEqual(call["max_bytes"], 2000000)
        self.assertEqual(reply.status, 202)
        self.assertEqual(reply.headers["retry-after"], "5")
        self.assertEqual(broadcaster.verdict(reply).retry_after, 5)
        status = broadcaster.get_status(transport, "https://arc.test", TXID)
        self.assertEqual(status.body, {})
        self.assertEqual(transport.calls[1]["url"], "https://arc.test/tx/" + TXID)
        self.assertEqual(broadcaster.get_policy(transport, "https://arc.test"), {"fee": 1})
        with self.assertRaises(errors.ServiceError):
            broadcaster.get_policy(transport, "https://arc.test")

    def test_unknown_statuses_stay_pending(self):
        for method, status in (("POST", 500), ("GET", 500), ("POST", 201)):
            got = broadcaster.verdict(broadcaster.Reply(method, status, {}, {}))
            self.assertEqual((got.double_spend_state, got.resubmit), ("pending", False))
        got = broadcaster.verdict(broadcaster.Reply("POST", 429, {"Retry-After": "9"}, {}))
        self.assertEqual((got.double_spend_state, got.resubmit, got.retry_after), ("pending", True, 9))


class TestTxAndFinality(CoreCase):
    def test_parse_hex_rules(self):
        for text, reason in (("", "no data"), ("  ", "no data"), ("0g", "not hex"), ("abc", "not hex")):
            with self.assertRaises(errors.ParseError) as ctx:
                tx.parse_hex(text)
            self.assertEqual(ctx.exception.reason, reason)
        with self.assertRaises(errors.TooLarge):
            tx.parse_hex("00" * 1000001)

    def test_is_final_uses_inputs(self):
        raw = ("01000000" "01" + "11" * 32 + "00000000" "00" "feffffff" "01"
               "0100000000000000" "00" "10270000")
        parsed = tx.parse_hex(raw)
        self.assertEqual(parsed.locktime, 10000)
        self.assertFalse(finality.is_final(parsed, 10000, 0))
        self.assertTrue(finality.is_final(parsed, 10001, 0))

    def test_ef_needs_parent_hash_to_match(self):
        raw = tx.parse_hex("01000000" "01" + "11" * 32 + "00000000" "00" "ffffffff" "00" "00000000")
        with self.assertRaises(errors.CoreError) as ctx:
            tx.to_extended_format(raw, [])
        self.assertEqual(ctx.exception.reason, "parent missing")


class TestLifecycleUnits(CoreCase):
    def snapshot(self, **over):
        now = datetime.datetime(2026, 12, 1, 10, 0, 0)
        base = dict(status="new", exception="none", held="none", odoo_target="draft",
                    accepted_at=None, settled_at=None,
                    expires_at=now + datetime.timedelta(minutes=15),
                    monitoring_ends_at=now + datetime.timedelta(minutes=15 + 1440),
                    expected_sats=1000, threshold_sats=1000, speed_policy="1",
                    pos_closed=False, test_mode=False, outputs=())
        base.update(over)
        return lifecycle.InvoiceSnapshot(**base), now

    def test_next_check_and_events_with_naive_times(self):
        snap, now = self.snapshot()
        result = lifecycle.evaluate(snap, now)
        self.assertEqual(result.next_check_at - now, datetime.timedelta(seconds=60))
        self.assertEqual((result.status, result.events, result.settled_outputs), ("new", [], []))
        late = lifecycle.evaluate(snap, now + datetime.timedelta(minutes=30))
        self.assertEqual((late.status, late.odoo_target), ("expired", "cancel"))
        self.assertEqual(late.events, ["status:new>expired"])

    def test_settled_invoice_is_checked_every_ten_minutes(self):
        snap, now = self.snapshot(status="settled", odoo_target="done", accepted_at=now_value())
        result = lifecycle.evaluate(snap, now)
        self.assertEqual(result.next_check_at - now, datetime.timedelta(seconds=600))

    def test_a_new_payment_is_due_one_minute_before_expiry_and_ten_seconds_after_it(self):
        snap, _now = self.snapshot()
        expires = snap.expires_at
        minute = datetime.timedelta(seconds=60)
        before = lifecycle.evaluate(snap, expires - minute - datetime.timedelta(seconds=50))
        self.assertEqual(before.next_check_at, expires - minute)
        last = lifecycle.evaluate(snap, expires - minute)
        self.assertEqual(last.next_check_at, expires)
        ten = datetime.timedelta(seconds=10)
        end = lifecycle.evaluate(snap._replace(decided=False), expires)
        self.assertEqual((end.status, end.next_check_at), ("new", expires + ten))
        self.assertEqual(lifecycle.evaluate(snap, expires).status, "expired")
        after = lifecycle.evaluate(snap, expires + datetime.timedelta(seconds=15))
        self.assertEqual(after.next_check_at, expires + datetime.timedelta(seconds=75))
        self.assertEqual(lifecycle.expiry_checks(expires), [expires - minute, expires + ten])

    def test_a_payment_expires_only_after_an_answer_asked_after_expiry(self):
        snap, _now = self.snapshot(decided=False)
        for minutes in (0, 60, 3000):
            at = snap.expires_at + datetime.timedelta(minutes=minutes)
            result = lifecycle.evaluate(snap, at)
            self.assertEqual((result.status, result.odoo_target, result.delayed, result.watching),
                             ("new", "draft", True, True))
        self.assertEqual(lifecycle.evaluate(snap._replace(decided=True), at).status, "expired")
        # A Processing payment whose money is gone waits for it too: a new payment can be in it.
        lost = snap._replace(status="processing", odoo_target="pending")
        result = lifecycle.evaluate(lost, snap.expires_at)
        self.assertEqual((result.status, result.odoo_target), ("new", "pending"))
        self.assertEqual(
            lifecycle.evaluate(lost._replace(decided=True), snap.expires_at).status, "expired")

    def test_a_listed_payment_made_in_time_is_waited_for_until_it_counts(self):
        """Also when two services list it, and the proof of its block is missing."""
        for families in (("bsva",), ("bsva", "bitails")):
            snap, _now = self.snapshot(outputs=(self.output(counted=False, families=families),))
            result = lifecycle.evaluate(snap, snap.expires_at)
            self.assertEqual((result.status, result.delayed), ("new", True), families)
            self.assertEqual(lifecycle.evaluate(snap, snap.monitoring_ends_at).status, "expired")

    def test_a_payment_is_invalid_only_when_the_blocks_are_known(self):
        output = self.output(confirmations=0)
        snap, _now = self.snapshot(
            status="processing", odoo_target="pending", outputs=(output,), blocks_known=False)
        result = lifecycle.evaluate(snap, snap.monitoring_ends_at)
        self.assertEqual((result.status, result.odoo_target, result.delayed, result.watching),
                         ("processing", "pending", True, True))
        result = lifecycle.evaluate(snap._replace(blocks_known=True), snap.monitoring_ends_at)
        self.assertEqual((result.status, result.delayed), ("invalid", False))

    def test_the_watch_ends_only_with_a_complete_check(self):
        snap, _now = self.snapshot(status="expired", odoo_target="cancel", watch_complete=False)
        self.assertTrue(lifecycle.evaluate(snap, snap.monitoring_ends_at).watching)
        self.assertFalse(lifecycle.evaluate(
            snap._replace(watch_complete=True), snap.monitoring_ends_at).watching)
        self.assertTrue(lifecycle.evaluate(
            snap._replace(watch_complete=True),
            snap.monitoring_ends_at - datetime.timedelta(seconds=1)).watching)

    def test_the_checks_slow_down_an_hour_after_the_monitoring_end(self):
        snap, _now = self.snapshot(status="expired", odoo_target="cancel", watch_complete=False)
        for minutes, seconds in ((0, 60), (59, 60), (60, 600), (5000, 600)):
            at = snap.monitoring_ends_at + datetime.timedelta(minutes=minutes)
            self.assertEqual((lifecycle.evaluate(snap, at).next_check_at - at).total_seconds(), seconds)

    def test_only_a_new_payment_is_due_at_expiry_and_every_payment_at_monitoring_end(self):
        output = self.output(sats=1000, confirmations=0)
        snap, _now = self.snapshot(status="processing", odoo_target="pending", outputs=(output,))
        at = snap.expires_at - datetime.timedelta(seconds=30)
        result = lifecycle.evaluate(snap, at)
        self.assertEqual(result.status, "processing")
        self.assertEqual(result.next_check_at, at + datetime.timedelta(seconds=60))
        snap, _now = self.snapshot(status="settled", odoo_target="done", accepted_at=now_value())
        at = snap.monitoring_ends_at - datetime.timedelta(seconds=120)
        self.assertEqual(lifecycle.evaluate(snap, at).next_check_at, snap.monitoring_ends_at)

    def output(self, **over):
        now = datetime.datetime(2026, 12, 1, 10, 0, 0)
        values = dict(
            txid=TXID, vout=0, sats=2000, first_listed_at=now, on_time=True,
            families=("bsva", "bananablocks"), raw_ok=True, final=True, coinbase=False,
            double_spend_state="accepted", confirmations=1, counted=True, counted_at_settlement=True,
            gone=False)
        values.update(over)
        return lifecycle.OutputSnapshot(**values)

    def test_a_settled_payment_whose_output_is_gone_stays_settled_and_held(self):
        snap, now = self.snapshot(
            status="settled", exception="paid_over", held="pos_closed", odoo_target="pending",
            outputs=(self.output(gone=True),))
        result = lifecycle.evaluate(snap, now)
        self.assertEqual((result.status, result.exception, result.held, result.odoo_target),
                         ("settled", "paid_over", "pos_closed", "pending"))
        self.assertEqual(result.events, [])

    def test_more_money_after_settled_changes_nothing(self):
        snap, now = self.snapshot(
            status="settled", odoo_target="done",
            outputs=(self.output(sats=1000), self.output(txid="b" * 64, sats=500)))
        result = lifecycle.evaluate(snap, now)
        self.assertEqual((result.status, result.exception, result.odoo_target),
                         ("settled", "none", "done"))
        self.assertEqual(result.events, [])

    def test_a_lost_transaction_sends_processing_back_to_new_and_keeps_pending(self):
        snap, now = self.snapshot(
            status="processing", odoo_target="pending",
            outputs=(self.output(sats=1000, gone=True), self.output(txid="b" * 64, sats=400)))
        result = lifecycle.evaluate(snap, now)
        self.assertEqual((result.status, result.exception, result.odoo_target),
                         ("new", "paid_partial", "pending"))
        later = lifecycle.evaluate(snap, now + datetime.timedelta(minutes=16))
        self.assertEqual((later.status, later.exception, later.odoo_target, later.delayed),
                         ("new", "paid_partial", "pending", True))
        end = lifecycle.evaluate(snap, now + datetime.timedelta(minutes=15 + 1440))
        self.assertEqual((end.status, end.exception, end.odoo_target),
                         ("expired", "paid_partial", "cancel"))

    def test_only_a_payment_that_was_complete_in_time_is_waited_for_after_it_vanished(self):
        for lost, status in (
                ({"sats": 1000}, "new"),
                ({"sats": 900}, "expired"),
                ({"sats": 1000, "on_time": False}, "expired"),
                ({"sats": 1000, "double_spend_state": "conflict", "confirmations": 0}, "expired")):
            for before in ("new", "processing"):
                snap, now = self.snapshot(
                    status=before, odoo_target="pending", outputs=(self.output(gone=True, **lost),))
                result = lifecycle.evaluate(snap, now + datetime.timedelta(minutes=16))
                self.assertEqual(result.status, status, (before, lost))

    def test_a_conflict_drops_the_transaction_until_it_is_mined(self):
        snap, now = self.snapshot(
            status="processing", odoo_target="pending",
            outputs=(self.output(sats=1000, double_spend_state="conflict", confirmations=0),))
        self.assertEqual(lifecycle.evaluate(snap, now).status, "new")
        mined = self.output(sats=1000, double_spend_state="conflict", confirmations=1)
        snap, now = self.snapshot(status="processing", odoo_target="pending", outputs=(mined,))
        self.assertEqual(lifecycle.evaluate(snap, now).status, "settled")

    def test_invalid_comes_only_from_a_full_payment_not_settled_at_monitoring_end(self):
        waiting = self.output(confirmations=0, double_spend_state="pending", sats=1000)
        snap, now = self.snapshot(status="processing", odoo_target="pending", outputs=(waiting,))
        end = now + datetime.timedelta(minutes=15 + 1440)
        self.assertEqual(lifecycle.evaluate(snap, end).status, "invalid")
        lost = self.output(confirmations=0, double_spend_state="pending", sats=1000, gone=True)
        snap, now = self.snapshot(status="processing", odoo_target="pending", outputs=(lost,))
        self.assertEqual(lifecycle.evaluate(snap, end).status, "expired")

    def test_a_posted_point_of_sale_order_holds_a_settled_payment(self):
        snap, now = self.snapshot(
            status="processing", odoo_target="pending", pos_closed=True,
            outputs=(self.output(sats=1000),))
        result = lifecycle.evaluate(snap, now)
        self.assertEqual((result.status, result.held, result.odoo_target),
                         ("settled", "pos_closed", "pending"))

    def test_an_extra_output_below_the_speed_policy_does_not_hold_back_a_confirmed_payment(self):
        confirmed = self.output(sats=1000, confirmations=1)
        extra = self.output(txid="b" * 64, sats=500, confirmations=0, double_spend_state="pending")
        snap, now = self.snapshot(
            status="processing", odoo_target="pending", outputs=(confirmed, extra))
        self.assertEqual(lifecycle.evaluate(snap, now).status, "settled")
        end = now + datetime.timedelta(minutes=15 + 1440)
        self.assertEqual(lifecycle.evaluate(snap, end).status, "settled")
        short = self.output(sats=900, confirmations=1)
        snap, now = self.snapshot(
            status="processing", odoo_target="pending", outputs=(short, extra))
        self.assertEqual(lifecycle.evaluate(snap, now).status, "processing")

    def test_is_unconfirmed_assumes_no_double_spend_when_the_check_cannot_run(self):
        for state in ("unavailable", "skipped", "accepted"):
            snap, now = self.snapshot(
                speed_policy="0", status="processing", odoo_target="pending",
                outputs=(self.output(sats=1000, confirmations=0, double_spend_state=state),))
            self.assertEqual(lifecycle.evaluate(snap, now).status, "settled", state)
        for state in ("pending", "too_large"):
            snap, now = self.snapshot(
                speed_policy="0", status="processing", odoo_target="pending",
                outputs=(self.output(sats=1000, confirmations=0, double_spend_state=state),))
            self.assertEqual(lifecycle.evaluate(snap, now).status, "processing", state)
        snap, now = self.snapshot(
            speed_policy="0", status="processing", odoo_target="pending",
            outputs=(self.output(sats=1000, confirmations=1, double_spend_state="too_large"),))
        self.assertEqual(lifecycle.evaluate(snap, now).status, "settled")


def now_value():
    return datetime.datetime(2026, 12, 1, 10, 0, 0)


if __name__ == "__main__":
    unittest.main()
