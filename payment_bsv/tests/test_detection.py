"""Header store and Merkle proof flow against the mock chain."""

import json
import math
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2.errors
from psycopg2 import IntegrityError

from odoo import fields, sql_db
from odoo.tests import tagged
from odoo.tests.common import RecordCapturer
from odoo.tools import mute_logger

from ..bsv_core.address import script_for_address
from ..bsv_core.headers import ABSOLUTE_FLOOR_BITS, POW_LIMIT_BITS, bits_to_target
from ..bsv_core.util import display_hash, internal_hash, sha256d, write_varint
from . import mock_chain
from ._chain_case import CHAIN_MODULE, ChainCase
from ._check_case import CheckCase
from .mock_chain import MockTx, make_tx
from .test_key_setup import XPUB0, receive_addresses

ADDRESS = "mipcBbFg9gMiCh81Kj8tqqdgoZub1ZJRfn"


def target_to_bits(target):
    """Compact form of a target (the node's `GetCompact`)."""
    size = (target.bit_length() + 7) // 8
    if size <= 3:
        mantissa = target << (8 * (3 - size))
    else:
        mantissa = target >> (8 * (size - 3))
    if mantissa & 0x00800000:
        mantissa >>= 8
        size += 1
    return mantissa | (size << 24)


@tagged("post_install", "-at_install", "payment_bsv")
class TestFirstSync(ChainCase):

    def test_main_first_sync_checks_and_stores_the_window(self):
        result = self.step()
        self.assertTrue(result["agreed"])
        self.assertFalse(result["delayed"])
        rows = self.stored()
        self.assertEqual(len(rows), 160)
        tip = self.mc.main.tip
        self.assertEqual(rows[-1].height, tip.height)
        self.assertEqual(rows[-1].block_hash, tip.hash)
        chain = self.chain_row()
        self.assertTrue(chain.synced)
        self.assertEqual((chain.agreed_height, chain.agreed_hash), (tip.height, tip.hash))
        times = sorted(b.time for b in self.mc.main.blocks[-11:])
        self.assertEqual(chain.agreed_mtp, times[5])
        self.assertTrue(chain.last_ok_at)
        for family in ("bsva", "bananablocks", "bitails"):
            self.assertTrue(chain["last_ok_" + family], family)

    def test_cumulative_work_is_stored(self):
        self.step()
        rows = self.stored()
        work = [int(r.chain_work, 16) for r in rows]
        self.assertTrue(all(b > a for a, b in zip(work, work[1:])))
        step = work[1] - work[0]
        self.assertEqual(step, (1 << 256) // (bits_to_target(self.mc.main.bits) + 1))
        self.assertEqual(work[0], step)

    def test_main_uses_two_ranges_of_2016_for_the_real_window(self):
        with patch.dict(CHAIN_MODULE + ".FIRST_SYNC", {"main": 4032, "test": 50}):
            self.mc.chains["main"].__init__("main", 4040)
            self.step()
        self.assertEqual(len(self.stored()), 4032)
        self.assertEqual(self.mc.count("bananablocks", "/block/headers/"), 2)
        ranges = [c[2].rsplit("/", 1)[1] for c in self.mc.calls if "/block/headers/" in c[2]]
        self.assertEqual(ranges, ["%d-%d" % (900008, 902023), "%d-%d" % (902024, 904039)])

    def test_test_network_fetches_50_headers_one_by_one_from_bitails(self):
        with patch.dict(CHAIN_MODULE + ".FIRST_SYNC", {"main": 160, "test": 50}):
            result = self.step("test")
        self.assertTrue(result["agreed"])
        self.assertEqual(len(self.stored("test")), 50)
        self.assertEqual(self.mc.count("bitails", "/block/header/height/"), 50)
        self.assertEqual(self.mc.count("bananablocks"), 0)

    def test_one_family_alone_never_agrees(self):
        self.mc.fail("bananablocks", "timeout")
        self.mc.fail("bitails", "timeout")
        result = self.step()
        self.assertFalse(self.stored())
        self.assertTrue(result["delayed"])
        self.assertFalse(self.chain_row().last_ok_at)

    def test_first_sync_needs_bananablocks_on_main(self):
        self.mc.fail("bananablocks", "503", only="/block/headers/")
        result = self.step()
        self.assertFalse(self.stored())
        self.assertIn("first sync: headers not available", result["problems"])

    def test_absolute_floor_trips_and_hides_proofs(self):
        self.mc.main.__init__("main", 170, bits=POW_LIMIT_BITS)
        result = self.step()
        self.assertTrue(result["floor_tripped"])
        self.assertTrue(self.chain_row().floor_tripped)
        self.assertFalse(self.stored())
        self.assertIsNone(self.chain_row()._prove("aa" * 32))

    def test_floor_flag_clears_when_headers_pass_again(self):
        self.mc.main.__init__("main", 170, bits=POW_LIMIT_BITS)
        self.step()
        self.assertTrue(self.chain_row().floor_tripped)
        self.mc.main.__init__("main", 170)
        self.step()
        self.assertFalse(self.chain_row().floor_tripped)
        self.assertTrue(self.chain_row().synced)

    def test_test_network_has_no_floors(self):
        self.mc.test.__init__("test", 60, bits=POW_LIMIT_BITS)
        with patch.dict(CHAIN_MODULE + ".FIRST_SYNC", {"main": 160, "test": 30}):
            result = self.step("test")
        self.assertTrue(result["agreed"])
        self.assertFalse(result["floor_tripped"])

    def test_bad_compact_target_is_refused_on_both_networks(self):
        for network in ("main", "test"):
            self.mc.chains[network].__init__(network, 170, bits=0x1D00FFFF + 0x10000)
            result = self.step(network)
            self.assertFalse(self.stored(network))
            self.assertIn("headers: bad_bits", result["problems"], network)


@tagged("post_install", "-at_install", "payment_bsv")
class TestProofOfWork(ChainCase):
    proof_of_work = True

    def test_proof_of_work_is_checked(self):
        result = self.step()
        self.assertFalse(self.stored())
        self.assertFalse(self.chain_row().synced)
        self.assertIn("headers: pow", result["problems"])
        self.assertFalse(result["floor_tripped"])


@tagged("post_install", "-at_install", "payment_bsv")
class TestExtend(ChainCase):

    def setUp(self):
        super().setUp()
        self.step()

    def test_new_blocks_are_added(self):
        self.mc.main.mine(blocks=3)
        result = self.step()
        self.assertTrue(result["agreed"])
        rows = self.stored()
        self.assertEqual(rows[-1].height, self.mc.main.tip.height)
        self.assertEqual(len(rows), 163)
        self.assertEqual(self.chain_row().agreed_height, self.mc.main.tip.height)
        # Each header links to the one below it.
        for lower, upper in zip(rows, rows[1:]):
            self.assertEqual(upper.prev_hash, lower.block_hash)

    def test_run_pace_is_50_seconds(self):
        self.mc.main.mine()
        self.assertEqual(self.step(force=False).get("skipped"), "recent")
        self.assertEqual(self.stored()[-1].height, self.mc.main.tip.height - 1)
        self.chain_row().last_run_at = fields.Datetime.now() - timedelta(seconds=51)
        self.assertTrue(self.step(force=False)["agreed"])
        self.assertEqual(self.stored()[-1].height, self.mc.main.tip.height)

    def test_bitails_fills_in_up_to_ten_headers_when_bananablocks_has_none(self):
        self.mc.main.mine(blocks=14)
        self.mc.fail("bananablocks", "503", only="/block/headers/")
        self.step()
        self.assertEqual(self.stored()[-1].height, self.mc.main.tip.height - 4)
        self.assertEqual(self.mc.count("bitails", "/block/header/height/"), 10)
        self.mc.heal()
        self.mc.fail("bananablocks", "503", only="/block/headers/")
        self.step()
        self.assertEqual(self.stored()[-1].height, self.mc.main.tip.height)

    def test_relative_floor_trips_on_a_header_four_times_easier_than_the_median(self):
        target = bits_to_target(self.mc.main.bits)
        self.mc.main.mine(bits=target_to_bits(target * 5))
        result = self.step()
        self.assertTrue(result["floor_tripped"])
        self.assertEqual(self.stored()[-1].height, self.mc.main.tip.height - 1)
        self.assertIn("headers: relative_floor", result["problems"])
        self.assertTrue(self.chain_row().floor_tripped)

    def test_relative_floor_allows_exactly_four_times(self):
        target = bits_to_target(self.mc.main.bits)
        self.mc.main.mine(bits=target_to_bits(target * 4))
        result = self.step()
        self.assertFalse(result["floor_tripped"])
        self.assertEqual(self.stored()[-1].height, self.mc.main.tip.height)

    def test_absolute_floor_on_a_later_header(self):
        bits = target_to_bits(bits_to_target(ABSOLUTE_FLOOR_BITS) * 257)
        self.mc.main.mine(bits=bits)
        result = self.step()
        self.assertTrue(result["floor_tripped"])

    def test_prune_keeps_the_window(self):
        self.mc.main.mine(blocks=20)
        self.step()
        self.assertEqual(self.Chain._prune_headers("main"), 20)
        self.assertEqual(len(self.stored()), 160)
        self.assertEqual(self.stored()[0].height, self.chain_row().agreed_height - 159)

    def test_prune_keeps_headers_of_watched_invoices(self):
        self.mc.main.mine(blocks=20)
        self.step()
        invoice = self.make_invoice(ADDRESS)
        invoice.write({"issued_height": self.stored()[0].height, "watching": True})
        self.assertEqual(self.Chain._prune_headers("main"), 0)
        invoice.watching = False
        self.assertEqual(self.Chain._prune_headers("main"), 20)


@tagged("post_install", "-at_install", "payment_bsv")
class TestAgreedTip(ChainCase):

    def test_second_highest_tip_on_our_chain(self):
        self.mc.lag.update({"bananablocks": 1, "bitails": 3})
        result = self.step()
        self.assertTrue(result["agreed"])
        self.assertEqual(self.chain_row().agreed_height, self.mc.main.tip.height - 1)

    def test_two_families_at_the_same_height(self):
        self.mc.lag.update({"bitails": 5})
        self.step()
        self.assertEqual(self.chain_row().agreed_height, self.mc.main.tip.height)

    def test_a_tip_that_is_not_on_our_chain_does_not_count(self):
        self.step()
        tip = self.mc.main.tip
        self.mc.tip_override.update({
            "bananablocks": (tip.height, "ab" * 32), "bitails": (tip.height, "cd" * 32)})
        self.chain_row().last_ok_bitails = False
        result = self.step()
        self.assertTrue(result["delayed"])
        self.assertFalse(result["agreed"])

    def test_delay_does_not_move_last_ok_at(self):
        self.step()
        before = self.chain_row().last_ok_at
        self.chain_row().last_ok_at = before - timedelta(minutes=5)
        self.mc.fail("bananablocks", "timeout")
        self.mc.fail("bitails", "timeout")
        self.chain_row().last_ok_bitails = False
        self.chain_row().tips_json = "{}"
        result = self.step()
        self.assertTrue(result["delayed"])
        self.assertEqual(self.chain_row().last_ok_at, before - timedelta(minutes=5))

    def test_bitails_is_asked_every_ten_minutes_and_its_tip_is_remembered(self):
        self.step("test")
        self.assertEqual(self.mc.count("bitails", "/block/latest"), 1)
        result = self.step("test")
        self.assertEqual(self.mc.count("bitails", "/block/latest"), 1)
        self.assertTrue(result["agreed"])
        self.chain_row("test").last_ok_bitails = fields.Datetime.now() - timedelta(minutes=11)
        self.step("test")
        self.assertEqual(self.mc.count("bitails", "/block/latest"), 2)

    def test_a_remembered_tip_expires_after_15_minutes(self):
        self.step("test")
        chain = self.chain_row("test")
        memory = json.loads(chain.tips_json)
        memory["bitails"]["at"] = fields.Datetime.to_string(
            fields.Datetime.now() - timedelta(minutes=16))
        chain.tips_json = json.dumps(memory)
        chain.last_ok_bitails = fields.Datetime.now() - timedelta(minutes=5)
        result = self.step("test")
        self.assertTrue(result["delayed"])

    def test_main_asks_whatsonchain_and_bananablocks_every_run(self):
        self.step()
        self.step()
        self.assertEqual(self.mc.count("bsva", "/chain/info"), 2)
        self.assertEqual(self.mc.count("bananablocks", "/chain/info"), 2)
        self.assertEqual(self.mc.count("bitails", "/block/latest"), 1)


@tagged("post_install", "-at_install", "payment_bsv")
class TestReorg(ChainCase):

    def setUp(self):
        super().setUp()
        self.step()

    def test_heavier_branch_replaces_the_stored_one(self):
        old = [b.hash for b in self.mc.main.blocks[-3:]]
        self.mc.main.reorg(3, 4)
        result = self.step()
        self.assertTrue(result["reorg"])
        rows = self.stored()
        self.assertEqual(rows[-1].block_hash, self.mc.main.tip.hash)
        self.assertEqual(len(rows), 161)
        self.assertFalse(self.Header.search([("block_hash", "in", old)]))
        self.assertTrue(self.chain_row().last_reorg_at)
        for lower, upper in zip(rows, rows[1:]):
            self.assertEqual(upper.prev_hash, lower.block_hash)
            self.assertGreater(int(upper.chain_work, 16), int(lower.chain_work, 16))
        self.assertEqual(self.chain_row().agreed_height, self.mc.main.tip.height)

    def test_outputs_in_removed_blocks_lose_their_block(self):
        tx = self.mc.main.pay(ADDRESS, 1000, confirmed=True)
        self.step()
        block = self.mc.main.block_of(tx.txid)
        invoice = self.make_invoice(ADDRESS)
        output = self.env["payment.bsv.output"].create({
            "invoice_id": invoice.id, "txid": tx.txid, "vout": 0, "sats": 1000,
            "block_hash": block.hash, "block_height": block.height, "confirmations": 1,
        })
        other = self.env["payment.bsv.output"].create({
            "invoice_id": invoice.id, "txid": "11" * 32, "vout": 0, "sats": 5,
            "block_hash": self.mc.main.blocks[-30].hash, "block_height": 1, "confirmations": 9,
        })
        self.mc.main.reorg(1, 3)
        self.step()
        self.assertFalse(output.block_hash)
        self.assertEqual((output.block_height, output.confirmations), (0, 0))
        self.assertEqual(other.confirmations, 9)
        # The transaction went back to the mempool and can be mined again.
        self.assertIn(tx.txid, self.mc.main.mempool)

    def test_branch_with_less_work_is_refused(self):
        stored_tip = self.stored()[-1].block_hash
        easier = target_to_bits(bits_to_target(self.mc.main.bits) * 2)
        self.mc.main.reorg(3, 4, bits=easier)
        result = self.step()
        self.assertIn("reorg: not_more_work", result["problems"])
        self.assertEqual(self.stored()[-1].block_hash, stored_tip)
        self.assertFalse(self.chain_row().last_reorg_at)

    def test_deeper_fork_is_found_in_the_wider_search(self):
        with patch.dict(CHAIN_MODULE + ".REORG_DEPTH", {"main": 5, "test": 5}):
            self.mc.main.reorg(8, 9)
            result = self.step()
        self.assertTrue(result["reorg"])
        self.assertEqual(self.stored()[-1].block_hash, self.mc.main.tip.hash)
        self.assertEqual(len(self.stored()), 161)

    def test_fork_below_the_window_starts_a_new_first_sync(self):
        from .mock_chain import MockChain
        other = MockChain(main_blocks=175, salt=77)
        self.mc.chains["main"] = other.chains["main"]
        first, second = datetime(2030, 1, 1, 10, 0, 0), datetime(2030, 1, 1, 10, 5, 0)
        with patch.object(fields.Datetime, "now", staticmethod(lambda *args: first)):
            result = self.step()
        self.assertTrue(result["reorg"])
        self.assertFalse(self.stored())
        self.assertFalse(self.chain_row().synced)
        self.assertEqual(self.chain_row().last_reorg_at, first)
        with patch.object(fields.Datetime, "now", staticmethod(lambda *args: second)):
            self.step()
        self.assertEqual(self.stored()[-1].block_hash, self.mc.main.tip.hash)
        self.assertTrue(self.chain_row().synced)
        self.assertEqual(self.chain_row().last_reorg_at, second)

    def test_a_new_first_sync_clears_the_block_of_outputs_that_are_no_longer_stored(self):
        from .mock_chain import MockChain
        invoice = self.make_invoice(ADDRESS)
        output = self.env["payment.bsv.output"].create({
            "invoice_id": invoice.id, "txid": "22" * 32, "vout": 0, "sats": 1000,
            "block_hash": self.mc.main.blocks[-5].hash, "block_height": self.mc.main.blocks[-5].height,
            "confirmations": 5,
        })
        other = MockChain(main_blocks=175, salt=77)
        self.mc.chains["main"] = other.chains["main"]
        self.step()
        self.step()
        self.assertFalse(output.block_hash)
        self.assertEqual((output.block_height, output.confirmations), (0, 0))


@tagged("post_install", "-at_install", "payment_bsv")
class TestProofs(ChainCase):

    def setUp(self):
        super().setUp()
        self.tx = self.mc.main.pay(ADDRESS, 5000, confirmed=True)
        self.mc.main.mine(blocks=2)
        self.step()
        self.chain = self.chain_row()
        self.block = self.mc.main.block_of(self.tx.txid)

    def families(self):
        return [c[0] for c in self.mc.calls if "/proof" in c[2]]

    def test_proof_folds_to_a_stored_header(self):
        proof = self.chain._prove(self.tx.txid)
        self.assertEqual(proof["block_hash"], self.block.hash)
        self.assertEqual(proof["block_height"], self.block.height)
        self.assertEqual(proof["confirmations"], 3)
        self.assertEqual(proof["index"], 1)
        self.assertFalse(proof["coinbase_position"])
        self.assertEqual(self.families(), ["bananablocks"])

    def test_source_order_on_main_is_bananablocks_bitails_whatsonchain(self):
        self.mc.fail("bananablocks", "503")
        self.mc.fail("bitails", "timeout")
        proof = self.chain._prove(self.tx.txid)
        self.assertEqual(proof["block_hash"], self.block.hash)
        self.assertEqual(self.families(), ["bananablocks", "bitails", "bsva"])

    def test_source_order_on_test_is_bitails_then_whatsonchain(self):
        test_tx = self.mc.test.pay("mipcBbFg9gMiCh81Kj8tqqdgoZub1ZJRfn", 100, confirmed=True)
        self.step("test")
        # The header calls of the first sync use the whole budget: the hour is left to the checks.
        bitails = self.env.ref("payment_bsv.service_bitails_test")
        bitails.invalidate_recordset()
        self.assertFalse(bitails.used_in_hour)
        self.assertGreater(bitails.used_today, 23)
        self.mc.fail("bitails", "503")
        proof = self.chain_row("test")._prove(test_tx.txid)
        self.assertTrue(proof)
        self.assertEqual(self.families(), ["bitails", "bsva"])
        self.assertEqual(self.mc.count("bananablocks", "/proof"), 0)

    def test_a_proof_that_does_not_parse_moves_on_to_the_next_family(self):
        self.mc.proof_tamper["bananablocks"] = "garbage"
        proof = self.chain._prove(self.tx.txid)
        self.assertEqual(proof["block_hash"], self.block.hash)
        self.assertEqual(self.families(), ["bananablocks", "bitails"])

    def test_a_proof_for_another_transaction_moves_on(self):
        self.mc.proof_tamper["bananablocks"] = "txid"
        self.assertTrue(self.chain._prove(self.tx.txid))
        self.assertEqual(self.families(), ["bananablocks", "bitails"])

    def test_a_proof_with_a_changed_node_does_not_fold_to_a_stored_header(self):
        self.mc.proof_tamper["bananablocks"] = "node"
        self.mc.proof_tamper["bitails"] = "node"
        proof = self.chain._prove(self.tx.txid)
        self.assertTrue(proof)
        self.assertEqual(self.families(), ["bananablocks", "bitails", "bsva"])

    def test_every_family_failing_gives_no_proof(self):
        for family in ("bananablocks", "bitails", "bsva"):
            self.mc.proof_tamper[family] = "node"
        self.assertIsNone(self.chain._prove(self.tx.txid))
        self.assertEqual(len(self.families()), 3)

    def test_unknown_block_target_is_not_counted(self):
        for family in ("bananablocks", "bitails", "bsva"):
            self.mc.proof_tamper[family] = "unknown_block"
        self.assertIsNone(self.chain._prove(self.tx.txid))

    def test_block_hash_and_full_header_targets_both_work(self):
        self.mc.fail("bananablocks", "503")
        self.assertEqual(self.chain._prove(self.tx.txid)["block_hash"], self.block.hash)
        self.mc.heal()
        self.mc.fail("bananablocks", "503")
        self.mc.fail("bitails", "503")
        self.mc.proof_tamper["bsva"] = "header_kind"
        self.assertEqual(self.chain._prove(self.tx.txid)["block_hash"], self.block.hash)

    def test_a_block_that_is_not_stored_is_not_counted(self):
        old_tx = self.mc.main.pay(ADDRESS, 10, confirmed=False)
        self.mc.main.mine(txs=[old_tx])
        # Mined, but the store has not seen this block yet.
        self.assertIsNone(self.chain._prove(old_tx.txid))

    def test_unconfirmed_transaction_has_no_proof(self):
        pending = self.mc.main.pay(ADDRESS, 10)
        self.assertIsNone(self.chain._prove(pending.txid))
        self.assertEqual(self.families(), ["bananablocks", "bitails", "bsva"])

    def test_coinbase_position_is_index_zero(self):
        coinbase = self.block.txids[0]
        proof = self.chain._prove(coinbase)
        self.assertEqual(proof["index"], 0)
        self.assertTrue(proof["coinbase_position"])

    def test_confirmations_are_zero_above_the_agreed_tip(self):
        self.mc.lag.update({"bananablocks": 2, "bitails": 2})
        self.chain.last_ok_bitails = False
        self.chain.tips_json = "{}"
        self.step()
        self.assertEqual(self.chain_row().agreed_height, self.mc.main.tip.height - 2)
        self.assertEqual(self.chain._prove(self.tx.txid)["confirmations"], 1)
        late = self.mc.main.pay(ADDRESS, 7, confirmed=True)
        self.mc.lag.update({"bananablocks": 1, "bitails": 1})
        self.chain_row().last_ok_bitails = False
        self.step()
        self.assertEqual(self.chain_row().agreed_height, self.mc.main.tip.height - 1)
        self.assertEqual(self.chain_row()._prove(late.txid)["confirmations"], 0)

    def test_no_proof_while_the_floor_check_has_failed(self):
        self.chain.floor_tripped = True
        self.assertIsNone(self.chain._prove(self.tx.txid))
        self.assertEqual(self.families(), [])

    def test_proof_after_a_reorg_points_to_the_new_block(self):
        self.mc.main.reorg(3, 4)
        self.mc.main.mine(txs=[self.tx])
        self.step()
        proof = self.chain_row()._prove(self.tx.txid)
        self.assertEqual(proof["block_hash"], self.mc.main.block_of(self.tx.txid).hash)


# === THE CHECK PROCEDURE === #

CHECK_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_check"
NOTIFY_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_notify"
SERVICE_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_service"


class DetectionCase(CheckCase):
    network = "main"

    def setUp(self):
        super().setUp()
        self.sync()

    def arc_posts(self, service=None):
        return [r for r in self.mc.requests if r["method"] == "POST"
                and r["service"] in ((service,) if service else ("arc_gp", "arc_bsva_eu"))]

    def raw_calls(self, txid):
        return len([c for c in self.mc.calls if "/tx/%s/hex" % txid in c[2]])


@tagged("post_install", "-at_install", "payment_bsv")
class TestTwoFamilyRule(DetectionCase):

    def test_an_output_listed_by_one_family_is_recorded_but_not_counted(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        tx = self.pay(invoice.address, 100000)
        self.run_check()
        output = invoice.output_ids
        self.assertEqual((output.txid, output.vout, output.sats), (tx.txid, 0, 100000))
        self.assertEqual(output.first_listed_at, self.clock)
        self.assertFalse(output.counted)
        self.assertTrue(invoice.delayed)
        self.assertIn("only one data service answered", invoice.delayed_reason)
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))
        self.mc.heal()
        self.run_check(60)
        self.assertTrue(output.counted)
        self.assertFalse(invoice.delayed)
        self.assertEqual((invoice.status, invoice.received_sats), ("processing", 100000))

    def test_an_on_time_output_waiting_for_the_second_family_keeps_the_invoice_new(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("new", "none", "draft"))
        self.assertTrue(invoice.delayed)
        self.mc.heal()
        self.run_check(60)
        self.assertTrue(invoice.output_ids.on_time)
        self.assertEqual((invoice.status, invoice.exception), ("processing", "none"))
        self.assertFalse(invoice.delayed)

    def test_the_families_that_listed_an_output_are_kept_across_checks(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.output_ids.families, "bsva")
        self.mc.heal()
        self.mc.fail("bsva", "timeout")
        self.run_check(60)
        self.assertEqual(invoice.output_ids.families, "bananablocks,bsva")

    def test_an_on_time_output_waits_when_no_service_answers_at_expiry(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.mc.fail("bsva", "timeout")
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("new", "none", "draft"))
        self.assertTrue(invoice.delayed)
        self.mc.heal()
        self.run_check(60)
        self.assertEqual(invoice.status, "processing")

    def test_two_families_count_an_output_even_when_they_list_it_in_different_checks(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertFalse(invoice.output_ids.counted)
        self.mc.heal()
        self.mc.fail("bsva", "timeout")
        self.run_check(60)
        self.assertTrue(invoice.output_ids.counted)
        self.assertEqual(invoice.status, "processing")

    def test_the_families_of_an_unreadable_transaction_are_kept_until_it_is_read(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        self.mc.fail("bsva", "timeout", only="/hex")
        self.mc.fail("bitails", "timeout", only="/download/tx/")
        tx = self.pay(invoice.address, 100000)
        self.run_check(14 * 60)
        self.assertFalse(invoice.output_ids)
        self.assertIn(tx.txid, invoice.unfetched_txids)
        self.mc.heal()
        self.mc.fail("bsva", "timeout")
        self.run_check(2 * 60)
        self.assertGreater(self.clock, invoice.expires_at)
        output = invoice.output_ids
        self.assertEqual(output.families, "bananablocks,bsva")
        self.assertTrue(output.counted)
        self.assertTrue(output.on_time)
        self.assertEqual(invoice.status, "processing")
        self.assertFalse(invoice.unfetched_txids or invoice.unfetched_families)

    def test_an_output_listed_once_and_then_dropped_by_every_service_lets_the_invoice_expire(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout")
        tx = self.pay(invoice.address, 100000)
        self.run_check()
        self.mc.main.mempool.remove(tx.txid)
        self.mc.heal()
        self.run_check(16 * 60)
        self.assertEqual(invoice.status, "new")
        self.assertTrue(invoice.output_ids.gone_seen_at)
        self.run_check(10 * 60)
        self.assertTrue(invoice.output_ids.gone)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))

    def test_the_run_that_rebuilds_the_header_store_takes_no_gone_observation(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        output = invoice.output_ids
        self.assertTrue(output.counted)
        # A chain that shares nothing with the stored one: no family lists the payment any more.
        other = mock_chain.MockChain(main_blocks=175, salt=77)
        self.mc.chains["main"] = other.chains["main"]
        self.run_check(60)
        self.assertFalse(self.chain_row().synced)
        self.run_check(60)
        self.assertTrue(self.chain_row().synced)
        self.assertFalse(output.gone_seen_at)
        self.run_check(60)
        self.assertTrue(output.gone_seen_at)
        self.assertFalse(output.gone)

    def test_a_listing_before_expiry_keeps_its_time_when_the_raw_transaction_comes_later(self):
        invoice = self.make_payment()
        self.mc.fail("bsva", "timeout", only="/hex")
        self.mc.fail("bananablocks", "timeout", only="/hex")
        self.mc.fail("bitails", "timeout", only="/download/tx/")
        self.pay(invoice.address, 100000)
        self.run_check(14 * 60)
        listed_at = self.clock
        self.assertFalse(invoice.output_ids)
        self.run_check(2 * 60)
        self.assertGreater(self.clock, invoice.expires_at)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("new", "none", "draft"))
        self.assertTrue(invoice.delayed)
        self.mc.heal()
        self.run_check(60)
        output = invoice.output_ids
        self.assertEqual(output.first_listed_at, listed_at)
        self.assertTrue(output.on_time)
        self.assertEqual((invoice.status, invoice.exception), ("processing", "none"))
        self.assertFalse(invoice.unfetched_txids)

    def unlisted_unfetched(self):
        """A transaction listed before expiry whose raw cannot be read, then dropped from every mempool."""
        invoice = self.make_payment()
        self.mc.fail("bsva", "timeout", only="/hex")
        self.mc.fail("bananablocks", "timeout", only="/hex")
        self.mc.fail("bitails", "timeout", only="/download/tx/")
        tx = self.pay(invoice.address, 100000)
        self.run_check(14 * 60)
        self.assertIn(tx.txid, invoice.unfetched_txids)
        self.mc.main.mempool.remove(tx.txid)
        return invoice, tx

    def test_an_unfetched_transaction_that_every_service_dropped_lets_the_invoice_expire(self):
        invoice, tx = self.unlisted_unfetched()
        # The first run without a listing only marks it; it still holds the invoice.
        self.run_check(2 * 60)
        self.assertGreater(self.clock, invoice.expires_at)
        self.assertEqual(invoice.status, "new")
        self.assertIn(tx.txid, invoice.unfetched_txids)
        self.run_check(10 * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))
        self.assertFalse(invoice.delayed)
        self.assertFalse(invoice._bsv_waiting_unfetched())

    def test_a_vanished_unfetched_transaction_that_comes_back_keeps_its_first_listing_time(self):
        invoice, tx = self.unlisted_unfetched()
        listed_at = self.clock
        self.run_check(2 * 60)
        self.run_check(10 * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))
        self.mc.main.mempool.append(tx.txid)
        self.mc.heal()
        self.run_check(60)
        output = invoice.output_ids
        self.assertEqual(output.first_listed_at, listed_at)
        self.assertTrue(output.on_time)
        # An Expired payment never moves to Processing by itself.
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "paid_late", "cancel"))

    def test_an_unfetched_transaction_that_is_listed_again_is_kept(self):
        invoice, tx = self.unlisted_unfetched()
        self.run_check(2 * 60)
        self.mc.main.mempool.append(tx.txid)
        self.run_check(10 * 60)
        self.assertIn(tx.txid, invoice.unfetched_txids)
        self.assertEqual(invoice.status, "new")

    def test_an_unfetched_transaction_is_kept_while_a_service_does_not_answer(self):
        invoice, tx = self.unlisted_unfetched()
        self.mc.fail("bananablocks", "timeout")
        self.run_check(2 * 60)
        self.run_check(10 * 60)
        self.assertIn(tx.txid, invoice.unfetched_txids)
        self.assertEqual(invoice.status, "new")

    def test_a_vanished_unfetched_transaction_needs_no_more_status_calls(self):
        invoice, tx = self.unlisted_unfetched()
        stamp = fields.Datetime.to_string(self.clock)
        entry = [stamp, 0, stamp, 1]
        invoice.write({"network": "test", "unfetched_txids": json.dumps({tx.txid: entry})})
        listing = SimpleNamespace(seen={})
        invoice_class = type(invoice)
        with patch.object(invoice_class, "_bsv_unlisted_is_reliable", return_value=True), \
                patch.object(invoice_class, "_bsv_bitails_status", return_value="mempool") as status:
            invoice._bsv_drop_unfetched(None, listing, self.clock, self.clock, set(), set())
        status.assert_not_called()
        self.assertEqual(json.loads(invoice.unfetched_txids), {tx.txid: entry})

    def test_a_height_from_one_data_service_does_not_make_a_late_output_on_time(self):
        invoice = self.make_payment(speed="2")
        self.run_check(60)
        self.run_check(16 * 60)
        tx = self.pay(invoice.address, 100000, confirmed=True)
        block = self.mc.main.block_of(tx.txid)
        self.assertGreater(block.height, invoice.expiry_height)
        # One service reports a block below the expiry height for the same payment.
        with patch.object(type(invoice), "_bsv_height", lambda self, listing, txid: invoice.expiry_height):
            self.run_check(60)
        output = invoice.output_ids
        self.run_check(60)
        self.assertEqual(output.block_height, block.height)
        self.assertFalse(output.on_time)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))

    def test_the_unconfirmed_part_of_an_unreliable_answer_is_not_a_listing(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "unreliable")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertFalse(invoice.output_ids.counted)
        self.assertTrue(invoice.delayed)
        self.mc.main.mine()
        self.run_check(60)
        self.assertTrue(invoice.output_ids.counted)

    def test_a_truncated_answer_counts_as_no_listing(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "truncated")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertFalse(invoice.output_ids.counted)

    def test_a_confirmed_output_counts_when_the_mempool_part_is_unusable(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "unreliable")
        tx = self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        output = invoice.output_ids
        self.assertEqual(output.block_hash, self.mc.main.block_of(tx.txid).hash)
        self.assertTrue(output.counted)

    def test_a_confirmed_output_on_main_asks_bitails_when_one_family_is_missing(self):
        invoice = self.make_payment()
        self.mc.fail("bananablocks", "timeout", only="addresses/history")
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertTrue(self.mc.count("bitails", "/history") >= 1)
        self.assertTrue(invoice.output_ids.counted)

    def test_expiry_height_follows_the_agreed_tip_until_expiry_and_then_freezes(self):
        invoice = self.make_payment()
        height = invoice.expiry_height
        self.mc.main.mine(blocks=2)
        self.run_check(60)
        self.assertEqual(invoice.expiry_height, height + 2)
        self.mc.main.mine()
        self.run_check(16 * 60)
        self.assertEqual(invoice.expiry_height, height + 2)

    def test_an_output_first_seen_mined_above_the_expiry_height_is_late(self):
        invoice = self.make_payment(speed="2")
        self.run_check(60)
        self.run_check(16 * 60)
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(60)
        output = invoice.output_ids
        self.assertTrue(output.first_mined)
        self.assertFalse(output.on_time)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))

    def test_a_refund_transaction_is_never_an_output(self):
        invoice = self.make_payment()
        other = self.make_payment()
        tx = self.pay(invoice.address, 100000)
        self.env["payment.bsv.refund"].create({
            "invoice_id": other.id, "kind": "booked", "option": "rate_then", "txid": tx.txid})
        self.run_check()
        self.assertFalse(invoice.output_ids)

    def test_a_spend_of_the_address_is_fetched_once_and_never_an_output(self):
        invoice = self.make_payment()
        spend = make_tx([(b"\x51", 5)])
        self.mc.main.known[spend.txid] = spend
        self.mc.add_payment(invoice.address, spend.txid, None)
        self.run_check()
        self.run_check(60)
        self.assertFalse(invoice.output_ids)
        self.assertEqual(invoice.other_txids, spend.txid)
        self.assertEqual(self.raw_calls(spend.txid), 1)


@tagged("post_install", "-at_install", "payment_bsv")
class TestBeforeIssue(DetectionCase):
    """An output already in a block below the height at which the address was handed out."""

    def old_payment(self, blocks_after=1):
        """A payment record whose address received 100,000 satoshis in a block before it was made.

        Returns `(invoice, transaction, block height of the transaction)`.
        """
        address = receive_addresses(XPUB0)[self._used["main"]]
        tx = self.pay(address, 100000, confirmed=True)
        if blocks_after:
            self.mc.main.mine(blocks=blocks_after)
        self.sync()
        invoice = self.make_payment()
        self.assertEqual(invoice.address, address)
        return invoice, tx, self.mc.main.block_of(tx.txid).height

    def test_an_output_mined_before_the_hand_out_is_recorded_and_never_counted(self):
        invoice, tx, height = self.old_payment()
        self.assertLess(height, invoice.issued_height)
        with self.assertLogs(CHECK_MODULE, level="WARNING") as logs:
            self.run_check()
        output = invoice.output_ids
        self.assertEqual((output.txid, output.vout, output.sats), (tx.txid, 0, 100000))
        self.assertTrue(output.before_issue)
        self.assertFalse(output.counted)
        self.assertFalse(output.block_hash, "no proof is read for it")
        self.assertEqual((invoice.status, invoice.received_sats, invoice.odoo_target),
                         ("new", 0, "draft"))
        self.assertFalse(invoice.delayed)
        self.assertIn(
            "Output %s:0 on %s is older than the address was. It was not counted."
            % (tx.txid, invoice.address), "\n".join(logs.output))
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("expired", "none", "cancel"))
        self.assertEqual(len(invoice.output_ids), 1)
        self.assertFalse(invoice.output_ids.counted)

    def test_an_output_in_the_block_at_the_issued_height_counts(self):
        invoice, _tx, height = self.old_payment(blocks_after=0)
        self.assertEqual(height, invoice.issued_height)
        self.run_check()
        output = invoice.output_ids
        self.assertFalse(output.before_issue)
        self.assertTrue(output.counted)
        self.assertEqual((invoice.status, invoice.received_sats), ("settled", 100000))

    def test_a_proven_block_below_the_issued_height_makes_an_output_not_counted(self):
        invoice, _tx, height = self.old_payment()
        issued = invoice.issued_height
        # The data services report the block at the issued height; the proof shows the real one.
        with patch.object(type(invoice), "_bsv_height", lambda self, listing, txid: issued), \
                self.assertLogs(CHECK_MODULE, level="WARNING") as logs:
            self.run_check()
        output = invoice.output_ids
        self.assertEqual(output.block_height, height)
        self.assertTrue(output.before_issue)
        self.assertFalse(output.counted)
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))
        self.assertIn("is older than the address was. It was not counted.", "\n".join(logs.output))

    def test_an_unreadable_transaction_listed_below_the_issued_height_is_not_waited_for(self):
        invoice, tx, _height = self.old_payment()
        for service in ("bsva", "bananablocks", "bitails"):
            self.mc.fail(service, "404", only="/hex")
        self.run_check()
        self.assertFalse(invoice.output_ids)
        self.assertIn(tx.txid, json.loads(invoice.unfetched_txids))
        self.assertFalse(invoice._bsv_waiting_unfetched())
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("expired", "cancel"))
        self.assertFalse(invoice.delayed)


@tagged("post_install", "-at_install", "payment_bsv")
class TestFinalityInRun(DetectionCase):

    def test_a_height_lock_waits_for_the_tip(self):
        invoice = self.make_payment()
        tip = self.mc.main.tip.height
        self.pay(invoice.address, 100000, locktime=tip + 50, sequence=0)
        self.run_check()
        output = invoice.output_ids
        self.assertFalse(output.final)
        self.assertFalse(output.counted)
        self.assertEqual(invoice.status, "new")
        self.mc.main.mine(txs=[], blocks=60)
        self.run_check(60)
        self.assertTrue(output.final)
        self.assertTrue(output.counted)

    def test_a_time_lock_in_the_past_is_final_and_one_in_the_future_is_not(self):
        invoice = self.make_payment()
        other = self.make_payment()
        self.pay(invoice.address, 100000, locktime=1600000000, sequence=0)
        self.pay(other.address, 100000, locktime=1900000000, sequence=0)
        self.run_check()
        self.assertTrue(invoice.output_ids.final and invoice.output_ids.counted)
        self.assertFalse(other.output_ids.final or other.output_ids.counted)

    def test_a_mined_transaction_is_final(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True, locktime=2000000000, sequence=0)
        self.run_check()
        self.assertTrue(invoice.output_ids.final)
        self.assertTrue(invoice.output_ids.counted)


@tagged("post_install", "-at_install", "payment_bsv")
class TestDoubleSpendCheck(DetectionCase):

    def test_an_accepted_output_and_its_request(self):
        invoice = self.make_payment()
        tx = self.pay(invoice.address, 100000)
        self.run_check()
        output = invoice.output_ids
        self.assertEqual((output.double_spend_state, output.double_spend_instance, output.double_spend_submits),
                         ("accepted", "arc_gp", 1))
        post = self.arc_posts()[0]
        self.assertEqual(post["headers"]["Content-Type"], "text/plain")
        self.assertIn("0000000000ef", post["body"].decode("ascii"))
        self.assertEqual(self.mc.arc_posted["arc_gp"], {tx.txid})
        self.assertTrue(self.env.ref("payment_bsv.service_arc_gp").policy_json)

    def test_a_status_request_follows_on_the_instance_that_took_it(self):
        invoice = self.make_payment(speed="2")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "SENT_TO_NETWORK"
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "pending")
        self.assertEqual(invoice.output_ids.double_spend_instance, "arc_gp")
        self.mc.arc_status[tx.txid] = "SEEN_MULTIPLE_NODES"
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")
        self.assertEqual(len(self.arc_posts()), 1)
        self.assertEqual(self.mc.count("arc_gp", "/tx/%s" % tx.txid), 1)

    def test_a_rejected_466_is_a_conflict_with_the_competing_transactions(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        body = json.dumps({"status": 466, "txStatus": "REJECTED", "competingTxs": ["ab" * 32]})
        self.mc.arc_post_reply["arc_gp"] = (202, {}, body.encode())
        self.run_check()
        output = invoice.output_ids
        self.assertEqual(output.double_spend_state, "conflict")
        self.assertIn("ab" * 32, output.double_spend_detail)
        self.assertEqual((invoice.status, invoice.odoo_target), ("new", "draft"))

    def test_no_network_verdict_is_unavailable(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        body = json.dumps({"status": 463, "txStatus": "REJECTED", "extraInfo": "no network verdict"})
        self.mc.arc_post_reply["arc_gp"] = (202, {}, body.encode())
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "unavailable")

    def test_a_rejected_answer_with_any_other_code_is_a_conflict(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        body = json.dumps({"status": 463, "txStatus": "REJECTED", "extraInfo": "rejected"})
        self.mc.arc_post_reply["arc_gp"] = (202, {}, body.encode())
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")

    def test_a_busy_first_instance_hands_over_to_the_second(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.mc.fail("arc_gp", "503")
        self.run_check()
        output = invoice.output_ids
        self.assertEqual((output.double_spend_state, output.double_spend_instance, output.double_spend_submits),
                         ("accepted", "arc_bsva_eu", 2))
        self.assertTrue(self.env.ref("payment_bsv.service_arc_gp").blocked_until)

    def test_the_broadcaster_order_is_fixed_gorillapool_first(self):
        self.assertNotIn("bsv_broadcaster_order", self.provider._fields)
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_instance, "arc_gp")
        self.assertEqual(len(self.arc_posts("arc_bsva_eu")), 0)

    def test_code_460_rereads_the_policy_and_submits_once_more(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 460}')
        with self.assertLogs(CHECK_MODULE, "ERROR"):
            self.run_check()
        output = invoice.output_ids
        self.assertEqual((output.double_spend_state, output.double_spend_submits), ("unavailable", 2))
        self.assertEqual(len(self.arc_posts("arc_gp")), 2)
        self.assertTrue(self.mc.count("arc_gp", "/policy") >= 2)

    def test_code_460_that_clears_after_the_policy_read_is_accepted(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        replies = [(400, {}, b'{"status": 460}')]
        original = self.mc._arc

        def arc(service, method, path, body):
            if method == "POST" and replies:
                return replies.pop()
            return original(service, method, path, body)

        with patch.object(self.mc, "_arc", arc):
            self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")
        self.assertEqual(invoice.output_ids.double_spend_submits, 2)
        self.assertEqual(invoice.output_ids.double_spend_instance, "arc_gp")

    def test_code_476_is_submitted_again_on_later_runs_up_to_three_times(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 476}')
        for expected in (1, 2, 3):
            self.run_check(60)
            self.assertEqual(invoice.output_ids.double_spend_submits, expected)
            self.assertEqual(invoice.output_ids.double_spend_state, "pending")
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "unavailable")
        self.assertEqual(len(self.arc_posts("arc_gp")), 3)

    def test_a_post_that_times_out_still_counts_toward_the_ceiling(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.mc.fail("arc_gp", "timeout")
        self.mc.fail("arc_bsva_eu", "timeout")
        self.run_check(60)
        self.assertEqual((invoice.output_ids.double_spend_state, invoice.output_ids.double_spend_submits), ("pending", 2))
        self.run_check(60)
        self.assertEqual((invoice.output_ids.double_spend_state, invoice.output_ids.double_spend_submits), ("pending", 3))
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "unavailable")
        self.assertEqual(invoice.output_ids.double_spend_submits, 3)

    def test_a_post_held_back_by_the_budget_does_not_count(self):
        self.env.cr.execute(
            "UPDATE payment_bsv_service SET budget_per_min = 5, used_in_window = 0,"
            " window_start = now() AT TIME ZONE 'UTC' WHERE code IN ('arc_gp', 'arc_bsva_eu')")
        self.env.invalidate_all()
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertFalse(self.arc_posts())
        self.assertEqual(invoice.output_ids.double_spend_submits, 0)

    def test_any_other_400_code_is_a_conflict(self):
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.mc.arc_post_reply["arc_gp"] = (400, {}, b'{"status": 463}')
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")

    def test_a_status_404_submits_again_while_below_two_and_then_gives_up(self):
        invoice = self.make_payment(speed="2")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "RECEIVED"
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_submits, 1)
        self.mc.arc_posted.clear()
        self.run_check(60)
        self.assertEqual((invoice.output_ids.double_spend_state, invoice.output_ids.double_spend_submits), ("pending", 2))
        self.mc.arc_posted.clear()
        self.run_check(60)
        self.assertEqual((invoice.output_ids.double_spend_state, invoice.output_ids.double_spend_submits),
                         ("unavailable", 2))

    def test_a_conflict_is_found_after_the_output_left_the_address_lists(self):
        invoice = self.make_payment(speed="2")
        tx = self.pay(invoice.address, 100000)
        self.mc.arc_status[tx.txid] = "RECEIVED"
        self.run_check()
        self.assertTrue(invoice.output_ids.counted)
        self.mc.main.mempool.remove(tx.txid)
        self.mc.arc_status[tx.txid] = "DOUBLE_SPEND_ATTEMPTED"
        self.run_check(60)
        self.assertEqual(invoice.output_ids.double_spend_state, "conflict")
        # The transaction is dropped from the total: the payment is not Invalid.
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))

    def test_an_output_first_seen_mined_skips_the_check(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "skipped")
        self.assertFalse(self.arc_posts())

    def test_a_parent_that_cannot_be_fetched_keeps_the_output_pending(self):
        invoice = self.make_payment(speed="2")
        self.mc.main.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "pending")
        self.assertFalse(self.arc_posts())

    def _payer_transaction(self, invoice, inputs):
        """A payer transaction with the given `(parent txid, vout)` inputs, paying the invoice."""
        script = script_for_address(invoice.address, "main")
        raw = (1).to_bytes(4, "little") + write_varint(len(inputs))
        for prev, vout in inputs:
            raw += internal_hash(prev) + vout.to_bytes(4, "little")
            raw += write_varint(2) + b"\x01\x01" + (0xFFFFFFFF).to_bytes(4, "little")
        raw += write_varint(1) + (100000).to_bytes(8, "little") + write_varint(len(script)) + script
        raw += (0).to_bytes(4, "little")
        return self.mc.main.add_to_mempool(MockTx(raw))

    def test_more_than_fifty_inputs_are_still_checked(self):
        # The double-spend check runs whatever the number of inputs.
        invoice = self.make_payment(speed="0")
        parent = self.mc.main.add_to_mempool(make_tx([(b"\x51", 1000)] * 60))
        self._payer_transaction(invoice, [(parent.txid, vout) for vout in range(60)])
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "accepted")
        self.assertEqual(len(self.arc_posts()), 1)
        self.assertEqual(invoice.status, "settled")

    def _read_budgets(self):
        """The shipped budgets (the test case switches them off)."""
        self.env.ref("payment_bsv.service_woc_main").budget_per_min = 50
        self.env.ref("payment_bsv.service_bb_main").budget_per_min = 180
        self.env.ref("payment_bsv.service_bitails_main").budget_per_day = 800

    def test_the_parent_limit_is_the_per_minute_budget_of_the_raw_transaction_services(self):
        self._read_budgets()
        service = self.env["payment.bsv.service"]
        # bsva 50 and BananaBlocks 180 a minute, 70 % each, less the payer transaction itself.
        self.assertEqual(service._raw_tx_parent_limit("main"), 35 + 126 - 1)
        self.env.ref("payment_bsv.service_bb_main").budget_per_min = 0
        self.env.ref("payment_bsv.service_bb_main").budget_per_day = 0
        self.assertIsNone(service._raw_tx_parent_limit("main"))

    def test_more_parents_than_the_budget_allows_wait_for_one_confirmation(self):
        self._read_budgets()
        invoice = self.make_payment(speed="0")
        limit = self.env["payment.bsv.service"]._raw_tx_parent_limit("main")
        inputs = [(display_hash(sha256d(b"p%d" % index)), 0) for index in range(limit + 1)]
        tx = self._payer_transaction(invoice, inputs)
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "too_large")
        self.assertFalse(self.arc_posts())
        # Under "Is unconfirmed" it does not settle at 0 confirmations.
        self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"))
        self.run_check(60)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))
        self.assertEqual(invoice.output_ids.txid, tx.txid)

    def test_a_parent_above_the_size_cap_waits_for_one_confirmation(self):
        # Any oversized payer transaction or parent waits for 1 confirmation, so the double-spend
        # check cannot be skipped with a big parent.
        invoice = self.make_payment(speed="0")
        parent = self.mc.main.add_to_mempool(make_tx([(b"\x51" * 1000010, 1000)]))
        tx = self._payer_transaction(invoice, [(parent.txid, 0)])
        self.run_check()
        self.assertEqual(invoice.output_ids.double_spend_state, "too_large")
        self.assertFalse(self.arc_posts())
        self.assertEqual((invoice.status, invoice.odoo_target), ("processing", "pending"))
        self.run_check(60)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mine()
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))
        self.assertEqual(invoice.output_ids.txid, tx.txid)

    def test_a_big_payer_does_not_use_the_read_share_of_the_other_invoices(self):
        # 14 calls a minute for each raw transaction service, 10 of them used already.
        self.env.cr.execute(
            "UPDATE payment_bsv_service SET budget_per_min = 20, used_in_window = 10,"
            " window_start = now() AT TIME ZONE 'UTC' WHERE code IN ('woc_main', 'bb_main')")
        self.env.ref("payment_bsv.service_bitails_main").budget_per_day = 800
        self.env.invalidate_all()
        service = self.env["payment.bsv.service"]
        self.assertEqual(service._raw_tx_parent_limit("main"), 14 + 14 - 1)
        self.assertEqual(service._raw_tx_calls_free("main"), 8)
        big = self.make_payment(speed="0")
        small = self.make_payment(speed="0")
        parents = [self.mc.main.add_to_mempool(make_tx([(b"\x51", 1000)])) for _i in range(20)]
        paid = self.pay(small.address, 100000, confirmed=True)
        self._payer_transaction(big, [(p.txid, 0) for p in parents])
        self.run_check()
        # The other invoice's reads still work and the big one waits, not "too_large".
        self.assertEqual(small.output_ids.txid, paid.txid)
        self.assertTrue(small.output_ids.block_hash)
        self.assertEqual(big.output_ids.double_spend_state, "pending")
        self.assertFalse(any(self.raw_calls(p.txid) for p in parents))
        self.assertFalse(self.arc_posts())
        # A new minute: the check finishes, and each parent is read once.
        self.env.cr.execute(
            "UPDATE payment_bsv_service SET window_start = (now() AT TIME ZONE 'UTC')"
            " - interval '2 minutes' WHERE code IN ('woc_main', 'bb_main')")
        self.env.invalidate_all()
        self.run_check(60)
        self.assertEqual(big.output_ids.double_spend_state, "accepted")
        self.assertEqual([self.raw_calls(p.txid) for p in parents], [1] * 20)
        self.assertEqual(len(self.arc_posts()), 1)
        self.run_check(60)
        self.assertEqual([self.raw_calls(p.txid) for p in parents], [1] * 20)

    def test_parents_read_in_an_earlier_run_are_not_read_again(self):
        invoice = self.make_payment(speed="0")
        parents = [self.mc.main.add_to_mempool(make_tx([(b"\x51", 1000)])) for _i in range(3)]
        self._payer_transaction(invoice, [(p.txid, 0) for p in parents])
        cache = self.env["payment.bsv.raw.cache"]
        cache._keep("main", parents[0].txid, parents[0].hex)
        self.assertEqual(set(cache._cached("main", [p.txid for p in parents])), {parents[0].txid})
        self.run_check()
        self.assertEqual(self.raw_calls(parents[0].txid), 0)
        self.assertEqual([self.raw_calls(p.txid) for p in parents[1:]], [1, 1])
        # A raw transaction that does not hash to its txid is not kept.
        cache._keep("main", "ab" * 32, parents[0].hex)
        self.assertNotIn("ab" * 32, cache._cached("main", ["ab" * 32]))

    def test_a_submit_costs_ten_units_of_the_budget(self):
        self.env.cr.execute(
            "UPDATE payment_bsv_service SET budget_per_min = 5, used_in_window = 1,"
            " window_start = now() AT TIME ZONE 'UTC' WHERE code = 'arc_gp'")
        self.env.invalidate_all()
        invoice = self.make_payment(speed="2")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertFalse(self.arc_posts("arc_gp"))
        self.assertEqual(invoice.output_ids.double_spend_instance, "arc_bsva_eu")
        self.assertTrue(self.env.ref("payment_bsv.service_arc_bsva_eu").used_in_window >= 10)


@tagged("post_install", "-at_install", "payment_bsv")
class TestCoinbaseOutput(DetectionCase):

    def coinbase_paying(self, address, sats, height):
        script = script_for_address(address, "main")
        script_sig = height.to_bytes(4, "little") + b"x"
        raw = (1).to_bytes(4, "little") + write_varint(1) + b"\x00" * 32 + b"\xff\xff\xff\xff"
        raw += write_varint(len(script_sig)) + script_sig + b"\xff\xff\xff\xff"
        raw += write_varint(1) + sats.to_bytes(8, "little") + write_varint(len(script)) + script
        return MockTx(raw + (0).to_bytes(4, "little"))

    def test_a_coinbase_output_settles_only_at_one_hundred_confirmations(self):
        invoice = self.make_payment()
        height = self.mc.main.tip.height + 1
        coinbase = self.coinbase_paying(invoice.address, 100000, height)
        with patch.object(mock_chain, "make_coinbase", lambda *args: coinbase):
            self.mc.main.mine()
        self.run_check()
        output = invoice.output_ids
        self.assertTrue(output.coinbase)
        self.assertTrue(output.counted)
        self.assertEqual(output.confirmations, 1)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mine(txs=[], blocks=98)
        self.run_check(60)
        self.assertEqual(output.confirmations, 99)
        self.assertEqual(invoice.status, "processing")
        self.mc.main.mine(txs=[], blocks=1)
        self.run_check(60)
        self.assertEqual(output.confirmations, 100)
        self.assertEqual(invoice.status, "settled")

    def test_a_coinbase_transaction_is_flagged_by_its_shape_alone(self):
        invoice = self.make_payment()
        coinbase = self.coinbase_paying(invoice.address, 100000, 5)
        self.mc.main.mine(txs=[coinbase])
        self.run_check()
        self.assertTrue(invoice.output_ids.coinbase)
        self.assertEqual(invoice.status, "processing")


@tagged("post_install", "-at_install", "payment_bsv")
class TestProofsInRun(DetectionCase):

    def test_a_proof_that_does_not_parse_moves_on_to_the_next_family(self):
        invoice = self.make_payment()
        self.mc.proof_tamper["bananablocks"] = "garbage"
        tx = self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual(invoice.output_ids.block_hash, self.mc.main.block_of(tx.txid).hash)
        self.assertTrue(self.mc.count("bitails", "/proof") >= 1)

    def test_a_proof_for_an_unknown_block_gives_no_confirmations(self):
        invoice = self.make_payment()
        for family in ("bananablocks", "bitails", "bsva"):
            self.mc.proof_tamper[family] = "unknown_block"
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        output = invoice.output_ids
        self.assertFalse(output.block_hash)
        self.assertEqual(output.confirmations, 0)
        self.assertEqual(invoice.status, "processing")

    def test_a_proof_with_a_changed_node_is_not_accepted(self):
        invoice = self.make_payment()
        for family in ("bananablocks", "bitails", "bsva"):
            self.mc.proof_tamper[family] = "node"
        self.pay(invoice.address, 100000, confirmed=True)
        self.mc.main.mine()
        self.run_check()
        self.assertFalse(invoice.output_ids.block_hash)

    def test_a_reorg_removes_the_block_and_the_output_is_proven_again(self):
        invoice = self.make_payment(speed="6")
        tx = self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        output = invoice.output_ids
        first = output.block_hash
        self.assertTrue(first)
        self.mc.main.reorg(1, blocks=2)
        self.mc.main.mine(txs=[tx])
        self.run_check(60)
        self.assertEqual(output.block_hash, self.mc.main.block_of(tx.txid).hash)
        self.assertNotEqual(output.block_hash, first)
        self.assertFalse(output.gone)

    def test_confirmations_stop_while_the_floor_check_has_failed(self):
        invoice = self.make_payment(speed="6")
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual(invoice.output_ids.confirmations, 1)
        self.chain_row().floor_tripped = True
        with patch.object(type(self.chain_row()), "_step", lambda *a, **k: {"ran": False}):
            self.run_check(60)
        self.assertEqual(invoice.output_ids.confirmations, 0)


@tagged("post_install", "-at_install", "payment_bsv")
class TestOutputLimits(DetectionCase):

    def test_one_transaction_can_pay_two_payments(self):
        first = self.make_payment()
        second = self.make_payment()
        parent = make_tx([(b"\x51", 500000)])
        self.mc.main.known[parent.txid] = parent
        tx = make_tx([(first.address, 50000), (second.address, 60000)], parent=(parent.txid, 0))
        self.mc.main.add_to_mempool(tx)
        self.run_check()
        self.run_check(60)
        self.assertEqual((first.output_ids.txid, first.output_ids.vout, first.output_ids.sats),
                         (tx.txid, 0, 50000))
        self.assertEqual((second.output_ids.txid, second.output_ids.vout, second.output_ids.sats),
                         (tx.txid, 1, 60000))

    def test_a_payment_that_spends_the_output_of_another_payment_is_counted(self):
        first = self.make_payment()
        self.pay(first.address, 100000)
        self.run_check()
        self.assertEqual(first.received_sats, 100000)
        output = first.output_ids
        second = self.make_payment()
        # The shop's own wallet pays a second order with the coin the first one received.
        tx = make_tx([(second.address, 100000)], parent=(output.txid, output.vout))
        self.mc.main.add_to_mempool(tx)
        self.run_check(60)
        self.assertEqual(second.output_ids.mapped("txid"), [tx.txid])
        self.assertEqual(second.received_sats, 100000)
        self.assertEqual(second.status, "processing")

    def test_an_output_stored_for_another_payment_is_never_stored_again(self):
        first = self.make_payment()
        second = self.make_payment()
        tx = self.pay(first.address, 100000)
        self.Output.create({
            "invoice_id": second.id, "txid": tx.txid, "vout": 0, "sats": 100000,
            "first_listed_at": self.clock, "raw_ok": True, "final": True})
        self.run_check()
        self.assertFalse(first.output_ids)
        self.assertEqual(len(self.Output.search([("txid", "=", tx.txid)])), 1)

    def test_the_database_refuses_a_duplicate_output(self):
        invoice = self.make_payment()
        values = {"invoice_id": invoice.id, "txid": "ab" * 32, "vout": 0, "sats": 5}
        self.Output.create(values)
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.Output.create(values)

    def test_at_most_fifty_outputs_and_a_log_line(self):
        invoice = self.make_payment()
        parent = make_tx([(b"\x51", 500000)])
        self.mc.main.known[parent.txid] = parent
        tx = make_tx([(invoice.address, 1000)] * 51, parent=(parent.txid, 0))
        self.mc.main.add_to_mempool(tx)
        with self.assertLogs(NOTIFY_MODULE, "WARNING") as logs:
            self.run_check()
        self.assertEqual(len(invoice.output_ids), 50)
        self.assertEqual(invoice.received_sats, 50000)
        self.assertIn("Address %s has more than 50 payments, only the first 50 will be counted."
                      % invoice.address, " ".join(logs.output))
        self.run_check(60)
        self.assertEqual(len(invoice.output_ids), 50)

    def test_a_transaction_refused_for_the_cap_is_logged_once(self):
        invoice = self.make_payment()
        parent = make_tx([(b"Q", 500000)])
        self.mc.main.known[parent.txid] = parent
        self.mc.main.add_to_mempool(make_tx([(invoice.address, 1000)] * 50, parent=(parent.txid, 0)))
        self.run_check()
        self.assertEqual(len(invoice.output_ids), 50)
        parent2 = make_tx([(b"R", 500000)])
        self.mc.main.known[parent2.txid] = parent2
        late = make_tx([(invoice.address, 1000)], parent=(parent2.txid, 0))
        self.mc.main.add_to_mempool(late)
        with self.assertLogs(NOTIFY_MODULE, "WARNING") as logs:
            self.run_check(60)
        self.assertEqual(len([line for line in logs.output if "more than 50 payments" in line]), 1)
        with self.assertNoLogs(NOTIFY_MODULE, "WARNING"):
            # The note is written, so the next check puts the transaction aside and never reads it again.
            self.run_check(60)
            before = self.raw_calls(late.txid)
            self.run_check(60)
            self.run_check(60)
        self.assertEqual(self.raw_calls(late.txid), before)
        self.assertEqual(len(invoice.output_ids), 50)

    def test_a_history_page_token_delays_the_invoice_and_writes_a_log_line(self):
        invoice = self.make_payment()
        self.mc.pages.add(invoice.address)
        with self.assertLogs(NOTIFY_MODULE, "WARNING") as logs:
            self.run_check()
        self.assertTrue(invoice.delayed)
        self.assertIn("too many transactions at this address", invoice.delayed_reason)
        self.assertIn("Address %s has too many transactions." % invoice.address,
                      " ".join(logs.output))
        with self.assertNoLogs(NOTIFY_MODULE, "WARNING"):
            self.run_check(60)
        self.assertTrue(invoice.delayed)

    def test_a_transaction_over_the_cap_is_noted_delayed_and_logged(self):
        invoice = self.make_payment()
        huge = make_tx([(invoice.address, 100000), (b"\x6a" + b"\x00" * 1000100, 0)])
        self.mc.main.add_to_mempool(huge)
        with self.assertLogs(NOTIFY_MODULE, "WARNING") as logs:
            self.run_check()
        self.assertEqual(invoice.large_txids, huge.txid)
        self.assertFalse(invoice.output_ids)
        self.assertTrue(invoice.delayed)
        self.assertIn("transaction too large to check", invoice.delayed_reason)
        self.assertIn("A transaction to address %s is too large to check." % invoice.address,
                      " ".join(logs.output))
        before = self.raw_calls(huge.txid)
        self.run_check(60)
        self.assertEqual(self.raw_calls(huge.txid), before)
        self.assertTrue(invoice.delayed)


@tagged("post_install", "-at_install", "payment_bsv")
class TestTestNetworkRun(CheckCase):
    network = "test"

    def setUp(self):
        super().setUp()
        self.sync()

    def test_an_unconfirmed_output_counts_through_the_bitails_status_call(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        output = invoice.output_ids
        self.assertTrue(output.counted)
        self.assertEqual(output.double_spend_state, "skipped")
        self.assertTrue(self.mc.count("bitails", "/status") >= 1)
        self.assertFalse(invoice.delayed)
        self.assertFalse([c for c in self.mc.calls if c[0] in ("arc_gp", "arc_bsva_eu")])

    def test_bitails_is_asked_only_for_a_payment_with_something_to_confirm(self):
        invoice = self.make_payment(speed="6")
        before = self.mc.count("bitails", "/history")
        self.run_check()
        self.assertEqual(self.mc.count("bitails", "/history"), before)
        self.assertFalse(invoice.delayed)
        self.assertEqual(invoice.status, "new")
        self.pay(invoice.address, 100000)
        self.run_check(60)
        self.assertEqual(self.mc.count("bitails", "/history"), before + 1)
        self.assertTrue(invoice.output_ids.counted)
        self.assertFalse(invoice.delayed)
        # Counted: the payment waits for its confirmations without the Bitails history.
        self.mc.test.mine()
        for _ in range(3):
            self.run_check(600)
        self.assertEqual(self.mc.count("bitails", "/history"), before + 1)
        self.assertEqual(invoice.output_ids.confirmations, 1)
        self.assertEqual(invoice.status, "processing")
        self.assertFalse(invoice.delayed)

    def test_an_underpaid_payment_is_watched_without_the_bitails_history(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 40000)
        self.run_check()
        self.assertTrue(invoice.output_ids.counted)
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_partial"))
        self.assertTrue(invoice.watching)
        before = self.mc.count("bitails", "/history")
        for _ in range(5):
            self.run_check(60)
        self.assertEqual(self.mc.count("bitails", "/history"), before)
        self.assertFalse(invoice.delayed)
        # A second payment is new to the payment: Bitails is asked again.
        self.pay(invoice.address, 60000)
        self.run_check(60)
        self.assertEqual(self.mc.count("bitails", "/history"), before + 1)
        self.assertEqual(len(invoice.output_ids.filtered("counted")), 2)

    def test_a_run_waits_for_the_next_second_after_the_whatsonchain_tip(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        woc = self.env.ref("payment_bsv.service_woc_test")
        woc.write({"budget_per_sec": 1, "used_in_second": 0, "second_start": False})
        service_class = type(self.env["payment.bsv.service"])
        original = service_class._history_family

        def history_family(model, network, family, addresses, full_budget=False):
            if family == "bsva":
                # The second is taken, as by the tip of the chain step, until the next wait.
                model.env.cr.execute(
                    "UPDATE payment_bsv_service SET used_in_second = 1, second_start = "
                    "(now() AT TIME ZONE 'UTC') + interval '1 hour' WHERE id = %s", (woc.id,))
            return original(model, network, family, addresses, full_budget)

        waits = []

        def next_second(seconds):
            waits.append(seconds)
            self.env.cr.execute(
                "UPDATE payment_bsv_service SET second_start = NULL WHERE id = %s", (woc.id,))

        history = self.mc.count("bsva", "/addresses/history")
        with patch.object(service_class, "_history_family", history_family), \
                patch(SERVICE_MODULE + ".time.sleep", side_effect=next_second):
            self.run_check(60, network="test")
        self.assertTrue(waits)
        self.assertEqual(self.mc.count("bsva", "/addresses/history"), history + 1)
        self.assertTrue(invoice.output_ids.counted)
        self.assertFalse(invoice.delayed)

    def test_a_counted_output_whatsonchain_stops_listing_is_proven_through_the_bitails_status(self):
        invoice = self.make_payment()
        tx = self.pay(invoice.address, 100000)
        self.run_check()
        self.assertTrue(invoice.output_ids.counted)
        self.assertEqual(invoice.status, "processing")
        self.mc.test.mine()
        history = self.mc.count("bitails", "/history")
        status = self.mc.count("bitails", "/tx/%s/status" % tx.txid)
        # Mined, but no longer in the address history of WhatsOnChain, which still answers.
        with patch.object(self.mc.test, "history", lambda address: ([], [])):
            self.run_check(600)
        self.assertEqual(self.mc.count("bitails", "/history"), history)
        self.assertEqual(self.mc.count("bitails", "/tx/%s/status" % tx.txid), status + 1)
        output = invoice.output_ids
        self.assertEqual(output.block_hash, self.mc.test.block_of(tx.txid).hash)
        self.assertEqual(output.confirmations, 1)
        self.assertFalse(output.gone_seen_at)
        self.assertEqual(invoice.status, "settled")

    def test_without_bitails_one_family_is_not_enough(self):
        invoice = self.make_payment()
        self.mc.fail("bitails", "timeout")
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertFalse(invoice.output_ids.counted)
        self.assertTrue(invoice.delayed)

    def test_a_bitails_status_of_not_found_does_not_count(self):
        invoice = self.make_payment()
        tx = self.pay(invoice.address, 100000)
        original = self.mc._bitails

        def bitails(service, network, chain, path):
            if path.startswith("/tx/") and path.endswith("/status"):
                return 404, {}, b"not found"
            return original(service, network, chain, path)

        with patch.object(self.mc, "_bitails", bitails):
            self.run_check()
        self.assertEqual(invoice.output_ids.txid, tx.txid)
        self.assertFalse(invoice.output_ids.counted)

    def test_a_confirmed_output_counts_with_two_families_and_a_proof(self):
        invoice = self.make_payment()
        tx = self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(600)
        output = invoice.output_ids
        self.assertEqual(output.block_hash, self.mc.test.block_of(tx.txid).hash)
        self.assertEqual(output.confirmations, 1)
        self.assertEqual(invoice.status, "settled")

    def test_gone_needs_bitails_to_say_not_found(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(600)
        self.assertEqual(invoice.status, "settled")
        self.mc.test.reorg(1, blocks=2, requeue=False)
        for _ in range(3):
            self.run_check(600)
        self.assertTrue(invoice.output_ids.gone)
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))

    def test_a_bitails_status_of_mempool_means_the_output_is_not_gone(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(600)
        self.mc.test.reorg(1, blocks=2, requeue=False)
        original = self.mc._bitails

        def bitails(service, network, chain, path):
            if path.startswith("/tx/") and path.endswith("/status"):
                return self.mc._json({"status": "mempool"})
            return original(service, network, chain, path)

        with patch.object(self.mc, "_bitails", bitails):
            for _ in range(4):
                self.run_check(600)
        self.assertFalse(invoice.output_ids.gone_seen_at)
        self.assertEqual(invoice.status, "settled")


    def test_a_bitails_status_of_mempool_clears_an_earlier_gone_observation(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(600)
        self.mc.test.reorg(1, blocks=2, requeue=False)
        for _ in range(3):
            self.run_check(600)
            if invoice.output_ids.gone_seen_at:
                break
        self.assertTrue(invoice.output_ids.gone_seen_at)
        self.assertFalse(invoice.output_ids.gone)
        original = self.mc._bitails

        def bitails(service, network, chain, path):
            if path.startswith("/tx/") and path.endswith("/status"):
                return self.mc._json({"status": "mempool"})
            return original(service, network, chain, path)

        with patch.object(self.mc, "_bitails", bitails):
            self.run_check(600)
        self.assertFalse(invoice.output_ids.gone_seen_at)
        self.run_check(600)
        self.assertTrue(invoice.output_ids.gone_seen_at)
        self.assertFalse(invoice.output_ids.gone)
        self.assertEqual(invoice.status, "settled")


@tagged("post_install", "-at_install", "payment_bsv")
class TestTestNetworkShippedBudgets(CheckCase):
    """The test network with the call budgets the module ships, from the first header sync on."""

    network = "test"

    def setUp(self):
        super().setUp()
        self.env.ref("payment_bsv.service_woc_test").budget_per_min = 50
        self.env.ref("payment_bsv.service_bitails_test").budget_per_day = 800

    def test_a_payment_right_after_the_first_header_sync_is_counted(self):
        self.assertTrue(self.step("test")["agreed"])
        bitails = self.env.ref("payment_bsv.service_bitails_test")
        bitails.invalidate_recordset()
        # One call per header and the tip, with the whole budget, outside the hour of the checks.
        self.assertGreater(bitails.used_today, 23)
        self.assertFalse(bitails.used_in_hour)
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check(network="test")
        self.assertTrue(self.mc.count("bitails", "/history"))
        self.assertTrue(invoice.output_ids.counted)
        self.assertEqual(invoice.status, "processing")
        self.assertFalse(invoice.delayed)


def cron_triggers(env):
    """The triggers of the scheduled check created inside the `with` block."""
    cron = env.ref("payment_bsv.ir_cron_bsv_check")
    return RecordCapturer(env["ir.cron.trigger"].sudo(), [("cron_id", "=", cron.id)])


@tagged("post_install", "-at_install", "payment_bsv")
class TestPagePoll(DetectionCase):
    """The poll of an open payment page and the scheduled check it wakes."""

    FAR = timedelta(minutes=30)

    def setUp(self):
        super().setUp()
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = True

    def checked_in_order(self):
        """Patch the check of one invoice to note the order of the checked invoices."""
        order = []
        original = type(self.Invoice)._bsv_check_guarded

        def check(record, *args):
            order.append(record.id)
            return original(record, *args)

        self.enterContext(patch.object(type(self.Invoice), "_bsv_check_guarded", check))
        return order

    def test_a_poll_makes_no_outside_call_and_does_not_wait(self):
        invoice = self.make_payment(next_check_at=self.clock + self.FAR)
        self.pay(invoice.address, 100000)
        calls = len(self.mc.calls)
        with patch(SERVICE_MODULE + ".time") as clock, \
                patch.object(type(self.Invoice), "_bsv_run") as run:
            self.assertTrue(invoice._bsv_poll())
        clock.sleep.assert_not_called()
        run.assert_not_called()
        self.assertEqual(len(self.mc.calls), calls)
        self.env.invalidate_all()
        self.assertEqual(invoice.next_check_at, self.clock)
        self.assertFalse(invoice.last_check_at)
        self.assertEqual((invoice.status, invoice.received_sats), ("new", 0))

    def test_a_poll_wakes_the_scheduled_check_at_most_once_per_window(self):
        first = self.make_payment()
        second = self.make_payment(next_check_at=self.clock + self.FAR)
        other = self.make_payment(network="test")
        with cron_triggers(self.env) as triggers:
            self.assertTrue(first._bsv_poll())
            self.assertFalse(second._bsv_poll())
            self.assertFalse(first._bsv_poll())
            # Each network has its own window.
            self.assertTrue(other._bsv_poll())
        self.assertEqual(len(triggers.records), 2)
        # Odoo runs the check at once.
        self.assertEqual(set(triggers.records.mapped("call_at")), {self.clock})
        # A poll that does not wake the check still makes its payment due.
        self.env.invalidate_all()
        self.assertEqual(second.next_check_at, self.clock)
        # Once the 10 seconds are over, the next poll wakes the check again.
        self.env.cr.execute(
            "UPDATE payment_bsv_chain SET wake_claimed_at = wake_claimed_at - interval '11 seconds'")
        with cron_triggers(self.env) as triggers:
            self.assertTrue(second._bsv_poll())
        self.assertEqual(len(triggers.records), 1)

    def test_a_poll_never_runs_the_check_and_never_marks_the_scheduler_healthy(self):
        invoice = self.make_payment(next_check_at=self.clock + self.FAR)
        self.pay(invoice.address, 100000)
        healthy = self.clock - timedelta(minutes=5)
        self.chain_row().last_cron_ok_at = healthy
        # A wake that no cron worker has started for a minute: none runs.
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        self.env["ir.cron.trigger"].sudo().create(
            {"cron_id": cron.id, "call_at": self.clock - timedelta(seconds=60)})
        self.env.flush_all()
        with patch.object(type(self.Invoice), "_bsv_run") as run, \
                patch.object(type(cron), "method_direct_trigger") as direct:
            for _ in range(3):
                invoice._bsv_poll()
                self.advance(11)
                self.env.cr.execute(
                    "UPDATE payment_bsv_chain SET wake_claimed_at = "
                    "wake_claimed_at - interval '11 seconds'")
        run.assert_not_called()
        direct.assert_not_called()
        self.env.invalidate_all()
        self.assertEqual(self.chain_row().last_cron_ok_at, healthy)
        self.assertFalse(invoice.last_check_at)
        # The cron gate still counts from the last run of a cron worker.
        self.advance(6 * 60)
        self.assertFalse(self.provider._bsv_cron_running(self.chain_row()))

    def test_a_poll_of_a_payment_that_is_no_longer_watched_does_nothing(self):
        invoice = self.make_payment(next_check_at=self.clock + self.FAR)
        invoice.watching = False
        with cron_triggers(self.env) as triggers:
            self.assertFalse(invoice._bsv_poll())
        self.assertFalse(triggers.records)
        self.env.invalidate_all()
        self.assertEqual(invoice.next_check_at, self.clock + self.FAR)

    def test_a_polled_invoice_is_due_at_once_behind_the_ones_due_before_it(self):
        earlier = self.clock - timedelta(seconds=10)
        due = [self.make_payment(next_check_at=earlier) for _ in range(2)]
        polled = self.make_payment(next_check_at=self.clock + self.FAR)
        self.pay(polled.address, 100000)
        polled._bsv_poll()
        # A poll never moves a payment that is due already.
        due[1]._bsv_poll()
        self.env.invalidate_all()
        self.assertEqual(due[1].next_check_at, earlier)
        order = self.checked_in_order()
        with patch(CHECK_MODULE + ".CRON_LIMIT", 2):
            self.run_check(5)
        self.assertEqual(order, [due[0].id, due[1].id])
        self.assertFalse(polled.last_check_at)
        # Odoo runs the job again for the one the run could not take.
        self.run_check(0)
        self.assertEqual(order[2], polled.id)
        self.assertEqual(polled.status, "processing")

    def test_a_poll_wants_one_check(self):
        invoice = self.make_payment(next_check_at=self.clock + self.FAR)
        invoice._bsv_poll()
        self.run_check(1)
        first = invoice.last_check_at
        self.assertTrue(first)
        # The check used the poll up: Odoo running the job again does not check it again.
        self.run_check(1)
        self.assertEqual(invoice.last_check_at, first)
        # The next poll wants it again.
        invoice._bsv_poll()
        self.run_check(1)
        self.assertGreater(invoice.last_check_at, first)

    def test_polled_invoices_share_the_limit_and_the_rest_is_reported_as_remaining(self):
        invoices = [self.make_payment(next_check_at=self.clock + self.FAR) for _ in range(3)]
        for invoice in invoices:
            invoice._bsv_poll()
        reported = []

        def progress(cron, processed=0, remaining=None, **kwargs):
            if remaining is not None:
                reported.append(remaining)
            return math.inf

        with patch(CHECK_MODULE + ".CRON_LIMIT", 2), \
                patch.object(type(self.env["ir.cron"]), "_commit_progress", progress):
            self.run_check(5)
        # All 3 are reported, so Odoo runs the job again for the one the run could not take.
        self.assertEqual(reported, [3])
        self.assertEqual([bool(invoice.last_check_at) for invoice in invoices], [True, True, False])
        with patch(CHECK_MODULE + ".CRON_LIMIT", 2):
            self.run_check(0)
        self.assertTrue(invoices[2].last_check_at)

    def test_polls_never_put_a_payment_ahead_of_the_ones_due_before_it(self):
        due = self.make_payment(next_check_at=self.clock - timedelta(seconds=10))
        polled = [self.make_payment(next_check_at=self.clock + self.FAR) for _ in range(2)]
        for invoice in polled:
            invoice._bsv_poll()
        order = self.checked_in_order()
        with patch(CHECK_MODULE + ".CRON_LIMIT", 1):
            self.run_check(5)
            self.assertEqual(order, [due.id])
            # The pages poll again: the polled payments keep their place in line.
            for invoice in polled:
                invoice._bsv_poll()
            self.run_check(5)
        self.assertEqual(order, [due.id, polled[0].id])

    def test_the_run_reports_the_polled_invoices_as_remaining_too(self):
        self.make_payment()
        polled = self.make_payment(next_check_at=self.clock + self.FAR)
        polled._bsv_poll()
        reported = []

        def progress(cron, processed=0, remaining=None, **kwargs):
            if remaining is not None:
                reported.append(remaining)
            return math.inf

        with patch.object(type(self.env["ir.cron"]), "_commit_progress", progress):
            self.run_check(5)
        self.assertEqual(reported, [2])


@tagged("post_install", "-at_install", "payment_bsv")
class TestWakeClaimLock(ChainCase):
    """The wake claim while another connection holds the chain row. No chain step runs here, so
    the test's own transaction holds no lock on that row."""

    def test_the_wake_claim_skips_a_chain_row_another_transaction_holds(self):
        invoice = self.make_invoice(ADDRESS, network="test")
        other = sql_db.db_connect(self.env.cr.dbname).cursor()
        try:
            # The scheduled check holds the row during its chain step.
            other.execute("SELECT id FROM payment_bsv_chain WHERE network = 'test' FOR UPDATE NOWAIT")
            self.assertTrue(other.fetchone())
            # A statement that waited for the row would fail here instead of waiting.
            self.env.cr.execute("SET LOCAL lock_timeout = '2s'")
            with patch(CHECK_MODULE + ".CONCURRENCY_ERRORS", ()):
                self.assertFalse(invoice._bsv_claim_wake())
        finally:
            other.rollback()
            other.close()
        # Once the row is free the slot is taken.
        self.assertTrue(invoice._bsv_claim_wake())

    def test_a_poll_returns_at_once_while_the_scheduled_check_holds_the_chain_row(self):
        invoice = self.make_invoice(ADDRESS, network="test")
        invoice.sudo().next_check_at = fields.Datetime.now() + timedelta(minutes=30)
        self.env.flush_all()
        other = sql_db.db_connect(self.env.cr.dbname).cursor()
        try:
            other.execute("SELECT id FROM payment_bsv_chain WHERE network = 'test' FOR UPDATE NOWAIT")
            self.assertTrue(other.fetchone())
            # A statement that waited for the row would fail here instead of waiting.
            self.env.cr.execute("SET LOCAL lock_timeout = '2s'")
            with patch(CHECK_MODULE + ".CONCURRENCY_ERRORS", ()), cron_triggers(self.env) as triggers:
                self.assertFalse(invoice._bsv_poll())
            self.assertFalse(triggers.records)
        finally:
            other.rollback()
            other.close()
        invoice.invalidate_recordset()
        self.assertLessEqual(invoice.next_check_at, fields.Datetime.now())


@tagged("post_install", "-at_install", "payment_bsv")
class TestCronRun(DetectionCase):

    def test_a_cron_run_marks_every_processed_network_healthy(self):
        self.make_payment()
        self.provider.bsv_key_id = self.key_for("test")[0]
        self.run_check()
        for network in ("main", "test"):
            self.assertEqual(self.chain_row(network).last_cron_ok_at, self.clock)

    def test_a_run_out_of_time_stops_at_once_and_only_marks_the_health(self):
        first = self.make_payment()
        second = self.make_payment()
        other = self.make_payment(network="test")
        refunds = type(self.env["payment.bsv.refund"])

        def progress(cron, processed=None, remaining=None):
            return 0 if processed else math.inf

        calls = len(self.mc.calls)
        with patch.object(type(self.env["ir.cron"]), "_commit_progress", progress),                 patch.object(refunds, "_bsv_check_open") as refund_check,                 patch.object(type(first), "_bsv_daily_step") as daily:
            self.run_check()
        checked = [first.last_check_at, second.last_check_at]
        self.assertEqual(len([value for value in checked if value]), 1)
        self.assertFalse(other.last_check_at)
        self.assertFalse([c for c in self.mc.calls[calls:]
                          if "/bsv/test" in c[2] or "test-api.bitails" in c[2]])
        refund_check.assert_not_called()
        daily.assert_not_called()
        self.assertEqual(self.chain_row("main").last_cron_ok_at, self.clock)
        self.assertFalse(self.chain_row("test").last_cron_ok_at)

    def test_a_second_call_after_a_time_out_makes_no_call_before_the_clock_is_read(self):
        invoice = self.make_payment()
        calls = len(self.mc.calls)
        with patch.object(type(self.env["ir.cron"]), "_commit_progress", lambda *a, **k: 0):
            self.run_check()
        self.assertEqual(len(self.mc.calls), calls)
        self.assertFalse(invoice.last_check_at)
        self.assertFalse(self.chain_row("main").last_cron_ok_at)

    def test_nothing_is_called_without_a_wallet_key_and_without_payments(self):
        self.provider.bsv_key_id = False
        calls = len(self.mc.calls)
        self.run_check()
        self.assertEqual(len(self.mc.calls), calls)
        self.assertFalse(self.chain_row().last_cron_ok_at)

    def test_a_provider_with_a_wallet_key_is_checked_once_it_is_set_up(self):
        self.provider.bsv_key_id = self.key_for("main")[0]
        self.provider.is_live = True
        self.run_check()
        self.assertTrue(self.chain_row("main").last_cron_ok_at)

    def test_the_run_takes_the_oldest_due_invoices_up_to_the_limit_in_bulk_calls(self):
        invoices = [self.make_payment() for _ in range(5)]
        for offset, invoice in enumerate(invoices):
            invoice.next_check_at = self.clock - timedelta(seconds=100 - offset)
        calls = self.mc.count("bsva", "addresses/history")
        with patch(CHECK_MODULE + ".CRON_LIMIT", 3), patch(CHECK_MODULE + ".ADDRESS_BATCH", 2):
            self.run_check(0)
        self.assertEqual([bool(i.last_check_at) for i in invoices], [True, True, True, False, False])
        self.assertEqual(self.mc.count("bsva", "addresses/history") - calls, 2)

    def test_the_run_reports_the_due_invoices_it_could_not_take_as_remaining(self):
        invoices = [self.make_payment() for _ in range(5)]
        for offset, invoice in enumerate(invoices):
            invoice.next_check_at = self.clock - timedelta(seconds=100 - offset)
        reported = []

        def progress(cron, processed=0, remaining=None, **kwargs):
            if remaining is not None:
                reported.append(remaining)
            return math.inf

        with patch(CHECK_MODULE + ".CRON_LIMIT", 3), \
                patch.object(type(self.env["ir.cron"]), "_commit_progress", progress):
            self.run_check(0)
        # All 5 are reported, so Odoo runs the job again for the 2 the run could not take.
        self.assertEqual(reported, [5])
        self.assertEqual([bool(i.last_check_at) for i in invoices], [True, True, True, False, False])
        reported.clear()
        with patch(CHECK_MODULE + ".CRON_LIMIT", 3), \
                patch.object(type(self.env["ir.cron"]), "_commit_progress", progress):
            self.run_check(0)
        self.assertEqual(reported, [2])
        self.assertTrue(all(i.last_check_at for i in invoices))

    def test_a_payment_is_timed_by_the_history_read_that_listed_it(self):
        invoice = self.make_payment()
        self.advance(15 * 60 - 5)
        self.pay(invoice.address, 100000)
        asked = self.clock
        service = type(self.env["payment.bsv.service"])
        original = service._history

        def slow(record, *args, **kwargs):
            answers = original(record, *args, **kwargs)
            # Reading the history of the other due payments takes a while.
            self.advance(10)
            return answers

        with patch.object(service, "_history", slow):
            self.Invoice._bsv_run()
        self.env.invalidate_all()
        self.assertGreater(self.clock, invoice.expires_at)
        self.assertEqual(invoice.output_ids.first_listed_at, asked)
        self.assertTrue(invoice.output_ids.on_time)
        self.assertEqual(invoice.status, "processing")

    def test_a_commit_on_a_chain_row_meanwhile_does_not_fail_the_marks(self):
        self.make_payment()  # a watched payment keeps the network in the run
        chain_class = type(self.env["payment.bsv.chain"])
        original = chain_class.write
        failed = []

        def write(records, values):
            # A page poll committed its wake slot on the row after the transaction started.
            if "last_cron_ok_at" in values and not failed:
                failed.append(values)
                raise psycopg2.errors.SerializationFailure()
            return original(records, values)

        with patch.object(chain_class, "write", write), \
                patch.object(type(self.env["ir.cron"]), "_rollback_progress") as rollback:
            self.run_check(network="main")
        self.assertEqual(len(failed), 1)
        rollback.assert_called_once()
        self.assertEqual(self.chain_row().last_cron_ok_at, self.clock)
        self.assertEqual(self.chain_row().daily_run_at, self.clock)
        marked = self.clock

        def busy(records, values):
            if "last_cron_ok_at" in values:
                raise psycopg2.errors.SerializationFailure()
            return original(records, values)

        with patch.object(chain_class, "write", busy), \
                patch.object(type(self.env["ir.cron"]), "_rollback_progress") as rollback, \
                self.assertLogs(CHECK_MODULE, "INFO") as logs:
            self.run_check(network="main")
        # Tried twice, then left to the next run: the run itself does not fail.
        self.assertEqual(rollback.call_count, 2)
        self.assertIn("The chain rows are busy. The next run writes last_cron_ok_at.",
                      "\n".join(logs.output))
        self.assertEqual(self.chain_row().last_cron_ok_at, marked)

    def test_a_commit_on_the_chain_row_before_the_step_locks_it_does_not_fail_the_run(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        chain_class = type(self.env["payment.bsv.chain"])
        original = chain_class.try_lock_for_update
        failed = []

        def lock(records, *args, **kwargs):
            # A page poll committed its wake slot on the row after the snapshot started.
            if not failed:
                failed.append(records.network)
                raise psycopg2.errors.SerializationFailure()
            return original(records, *args, **kwargs)

        with patch.object(chain_class, "try_lock_for_update", lock), \
                patch.object(type(self.env["ir.cron"]), "_rollback_progress") as rollback:
            self.run_check(network="main")
        self.assertEqual(failed, ["main"])
        rollback.assert_called_once()
        # The step is left to the next run: the payments are checked and the run is healthy.
        self.assertEqual(invoice.status, "processing")
        self.assertEqual(self.chain_row().last_cron_ok_at, self.clock)

    def test_an_invoice_that_is_not_due_is_left_alone(self):
        invoice = self.make_payment()
        invoice.next_check_at = self.clock + timedelta(minutes=5)
        self.run_check(60)
        self.assertFalse(invoice.last_check_at)

    def test_one_failing_invoice_is_rolled_back_and_the_run_goes_on(self):
        first = self.make_payment()
        second = self.make_payment()
        original = type(first)._bsv_count

        def count(record, *args, **kwargs):
            if record.id == first.id:
                raise RuntimeError("broken")
            return original(record, *args, **kwargs)

        with patch.object(type(first), "_bsv_count", count), mute_logger(CHECK_MODULE):
            self.run_check(60)
        self.assertTrue(first.delayed)
        self.assertEqual(first.delayed_reason, "check failed: RuntimeError")
        self.assertFalse(first.last_check_at)
        self.assertTrue(second.last_check_at)

    def test_a_locked_invoice_is_skipped_until_the_next_run(self):
        first = self.make_payment()
        second = self.make_payment()

        def lock(record, **kwargs):
            return record.browse() if record.id == first.id else record

        with patch.object(type(first), "try_lock_for_update", lock):
            self.run_check(60)
        self.assertFalse(first.last_check_at)
        self.assertTrue(second.last_check_at)
        self.run_check(60)
        self.assertTrue(first.last_check_at)

    def test_the_daily_step_runs_once_a_day(self):
        self.make_payment()  # a watched payment keeps the network in the run
        self.run_check(network="main")
        self.assertEqual(self.chain_row().daily_run_at, self.clock)
        policies = self.mc.count("arc_gp", "/policy")
        self.assertTrue(policies >= 1)
        self.run_check(60, network="main")
        self.assertEqual(self.mc.count("arc_gp", "/policy"), policies)
        self.mc.main.mine(txs=[], blocks=20)
        with patch.object(type(self.env["payment.bsv.rate"]), "_gc_old_rates") as gc:
            self.run_check(25 * 3600, network="main")
        self.assertEqual(gc.call_count, 1)
        self.assertEqual(self.mc.count("arc_gp", "/policy"), policies + 1)
        self.assertEqual(len(self.stored()), 160)

    def test_the_refund_claims_are_checked_once_in_50_seconds_at_most(self):
        self.make_payment()  # a watched payment keeps the network in the run
        refunds = type(self.env["payment.bsv.refund"])
        with patch.object(refunds, "_bsv_check_open") as refund_check:
            self.run_check(60, network="main")
            self.assertEqual(refund_check.call_args_list[-1].args, (["main"],))
            self.assertEqual(self.chain_row().refunds_checked_at, self.clock)
            checked = self.clock
            # The runs that page polls wake in between check the payments only.
            for _ in range(4):
                self.run_check(10, network="main")
            self.assertEqual(refund_check.call_count, 1)
            self.assertEqual(self.chain_row().refunds_checked_at, checked)
            self.assertEqual(self.chain_row().last_cron_ok_at, self.clock)
            self.run_check(10, network="main")
        self.assertEqual(refund_check.call_count, 2)
        self.assertEqual(self.chain_row().refunds_checked_at, self.clock)

    def test_a_tripped_floor_writes_one_log_line_and_nothing_else(self):
        self.provider.bsv_key_id = self.key_for("test")[0]
        chain = self.chain_row("test")
        real_step = type(chain)._step

        def step(record, *args, **kwargs):
            result = real_step(record, *args, **kwargs)
            if record.network == "test":
                record.floor_tripped = True
                result["floor_tripped"] = True
            return result

        with patch.object(type(chain), "_step", step):
            with self.assertLogs(CHECK_MODULE, "WARNING") as logs:
                self.run_check(60, network="test")
            self.run_check(60, network="test")
        self.assertEqual(len([line for line in logs.output
                             if "Header check failed. Update the module." in line]), 1)
        self.assertFalse(self.env["mail.mail"].search_count([
            ("subject", "=", "Header check failed. Update the module.")]))
        self.assertFalse(self.env["mail.activity"].search_count([
            ("summary", "=", "Header check failed. Update the module.")]))


@tagged("post_install", "-at_install", "payment_bsv")
class TestRealCron(CheckCase):
    network = "main"
    patch_commits = False

    def test_the_scheduled_action_runs_the_check_and_marks_the_scheduler_healthy(self):
        self.sync()
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        self.advance(60)
        cron.method_direct_trigger()
        self.env.invalidate_all()
        self.assertEqual(invoice.status, "processing")
        self.assertEqual(self.chain_row().last_cron_ok_at, self.clock)
        self.assertTrue(self.provider._bsv_cron_running(self.chain_row()))
