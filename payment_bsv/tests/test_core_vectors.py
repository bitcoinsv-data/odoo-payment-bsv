"""Run every shared vector file through bsv_core.

Works inside Odoo and on its own:
    python -m unittest discover -s payment_bsv/tests -t payment_bsv/tests -p "test_core_*.py"
"""

import datetime
import hashlib
import json
import os
import sys
import unittest
from decimal import Decimal

try:
    from ..bsv_core.util import write_varint
    from ..bsv_core import (address, amounts, bip21, bip32, broadcaster, errors,
                            finality, headers, lifecycle, merkle, tx)
except (ImportError, ValueError):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bsv_core.util import write_varint
    from bsv_core import (address, amounts, bip21, bip32, broadcaster, errors,
                          finality, headers, lifecycle, merkle, tx)

try:
    from ._case import CoreCase
except ImportError:
    from _case import CoreCase

VECTORS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vectors")


def load(name):
    with open(os.path.join(VECTORS, *name.split("/")), "r", encoding="utf-8") as handle:
        data = json.load(handle, parse_float=Decimal)
    assert data["version"] == 1
    return data["cases"]


def error_class(name):
    return getattr(errors, name)


class VectorCase(CoreCase):
    def assert_raises_named(self, case, call):
        """The case names the exception class in `error` or `error_any_of`."""
        names = case.get("error_any_of") or [case["error"]]
        try:
            call()
        except errors.CoreError as exc:
            if "CoreError" in names:
                return exc
            self.assertIn(type(exc).__name__, names, case["name"])
            return exc
        self.fail("no error raised: %s" % case["name"])


class TestVectorFolder(CoreCase):
    def test_sha256sums(self):
        with open(os.path.join(VECTORS, "SHA256SUMS"), "r", encoding="utf-8") as handle:
            lines = [line.split() for line in handle.read().splitlines() if line.strip()]
        listed = set()
        for digest, path in lines:
            listed.add(path.lstrip("*"))
            with open(os.path.join(VECTORS, *path.lstrip("*").split("/")), "rb") as fh:
                self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), digest, path)
        found = set()
        for root, _, files in os.walk(VECTORS):
            for name in files:
                full = os.path.relpath(os.path.join(root, name), VECTORS).replace(os.sep, "/")
                found.add(full)
        self.assertEqual(found - listed, set(["SHA256SUMS"]))
        self.assertEqual(len(listed), 15)


class TestKeys(VectorCase):
    def test_keys(self):
        for case in load("keys/bip32.json"):
            with self.subTest(case["name"]):
                kind = case["kind"]
                if kind == "invalid":
                    exc = self.assert_raises_named(case, lambda: bip32.parse(case["extended_key"]))
                    self.assertIs(type(exc), error_class(case["error"]))
                    self.assertEqual(exc.reason, case["reason"])
                    continue
                if kind == "ckd_step":
                    parent = bip32.parse(case["extended_key"])
                    self.assertEqual(parent.depth, case["depth"])
                    for item in case["derivations"]:
                        child = bip32.ckd_pub(parent, int(item["path"]))
                        self.assertEqual(child.pubkey.hex(), item["pubkey_hex"])
                        self.assertEqual(address.address_from_pubkey(child.pubkey, child.network),
                                         item["address"])
                        self.assertEqual(bip32.serialize(child), item["child_extended_key"])
                else:
                    key = bip32.parse(case["extended_key"])
                    self.assertEqual((key.network, key.depth), (case["network"], case["depth"]))
                    self.assertEqual(bip32.serialize(key), case["extended_key"])
                    self.assertEqual(len(case["derivations"]), 20)
                    for item in case["derivations"]:
                        first, number = item["path"].split("/")
                        self.assertEqual(first, "0")
                        pub = bip32.receive_pubkey(key, int(number))
                        self.assertEqual(pub.hex(), item["pubkey_hex"])
                        self.assertEqual(address.address_from_pubkey(pub, key.network),
                                         item["address"])


class TestAddresses(VectorCase):
    def test_addresses(self):
        for case in load("addresses/p2pkh.json"):
            with self.subTest(case["name"]):
                if case["valid"]:
                    pub = bytes.fromhex(case["pubkey_hex"])
                    self.assertEqual(address.address_from_pubkey(pub, case["network"]),
                                     case["address"])
                    h160 = address.parse_address(case["address"], case["network"])
                    self.assertEqual(h160.hex(), case["hash160_hex"])
                    self.assertEqual(address.script_for_address(case["address"], case["network"]).hex(),
                                     case["script_hex"])
                else:
                    with self.assertRaises(errors.ParseError):
                        address.parse_address(case["address"], case["network"])


class TestBip21(VectorCase):
    def test_uris(self):
        for case in load("bip21/uris.json"):
            with self.subTest(case["name"]):
                self.assertEqual(bip21.payment_uri(case["address"], case["sats"]), case["uri"])
                self.assertEqual(bip21.address_only(case["address"]), case["address_only"])


def expand(generate):
    """Expand a `repeat_output` recipe into raw bytes."""
    assert generate["kind"] == "repeat_output"
    out = [generate["version"].to_bytes(4, "little"), bytes([len(generate["inputs"])])]
    for item in generate["inputs"]:
        script = bytes.fromhex(item.get("script_sig_hex", ""))
        out += [bytes.fromhex(item["prev_txid"])[::-1], item["vout"].to_bytes(4, "little"),
                bytes([len(script)]), script, item["sequence"].to_bytes(4, "little")]
    script = bytes.fromhex(generate["output"]["script_hex"])
    one = generate["output"]["satoshis"].to_bytes(8, "little") + bytes([len(script)]) + script
    out.append(write_varint(generate["count"]))
    out.append(one * generate["count"])
    out.append(generate["locktime"].to_bytes(4, "little"))
    return b"".join(out)


class TestTx(VectorCase):
    def test_parse(self):
        for case in load("tx/parse.json"):
            with self.subTest(case["name"]):
                if "generate" in case:
                    raw = expand(case["generate"])
                    self.assertEqual(len(raw), case["expected_size"])
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), case["expected_sha256"])
                    call = lambda raw=raw: tx.parse(raw)
                else:
                    call = lambda: tx.parse_hex(case["raw_hex"])
                if not case["valid"]:
                    exc = self.assert_raises_named(case, call)
                    self.assertEqual(exc.reason, case["reason"])
                    continue
                parsed = call()
                self.assertEqual(tx.tx_id(parsed), case["txid"])
                self.assertEqual(parsed.version, case["version"])
                self.assertEqual(parsed.locktime, case["locktime"])
                self.assertEqual(tx.is_coinbase(parsed), case["is_coinbase"])
                if "inputs" in case:
                    got = [{"prev_txid": i.prev_txid, "vout": i.vout,
                            "script_sig_hex": i.script_sig.hex(), "sequence": i.sequence}
                           for i in parsed.inputs]
                    self.assertEqual(got, case["inputs"])
                if "outputs" in case:
                    got = [{"satoshis": o.satoshis, "script_hex": o.script.hex()}
                           for o in parsed.outputs]
                    self.assertEqual(got, case["outputs"])
                else:
                    rep = case["outputs_repeat"]
                    self.assertEqual(len(parsed.outputs), rep["count"])
                    self.assertEqual(parsed.outputs[0].satoshis, rep["satoshis"])

    def test_extended_format(self):
        for case in load("tx/ef.json"):
            with self.subTest(case["name"]):
                def build():
                    parsed = tx.parse_hex(case["raw_hex"])
                    return tx.to_extended_format(parsed, case["parents"])
                if case["valid"]:
                    self.assertEqual(build().hex(), case["ef_hex"])
                else:
                    self.assertIsNone(case["ef_hex"])
                    exc = self.assert_raises_named(case, build)
                    self.assertEqual(exc.reason, case["reason"])


class TestFinality(VectorCase):
    def test_finality(self):
        for case in load("finality/cases.json"):
            with self.subTest(case["name"]):
                self.assertEqual(finality.is_final_values(
                    case["locktime"], case["sequences"], case["next_height"], case["mtp"]),
                    case["final"])


class TestBroadcaster(VectorCase):
    def test_replies(self):
        for case in load("broadcaster/replies.json"):
            with self.subTest(case["name"]):
                reply = broadcaster.Reply(case["method"], case["http_status"],
                                          case["headers"], case["body"])
                got = broadcaster.verdict(reply, case["double_spend_submits_before"], case["prior_460_count"])
                self.assertEqual(got.double_spend_state, case["expected_double_spend_state"])
                self.assertEqual(got.resubmit, case["expected_resubmit"])
                self.assertEqual(got.reread_policy, case["expected_reread_policy"])
                self.assertEqual(got.module_error, case["expected_module_error"])
                self.assertEqual(got.competing_txs, case["expected_competing_txs"])
                self.assertEqual(got.submits_after, case["expected_double_spend_submits_after"])


class TestHeaders(VectorCase):
    def test_chain(self):
        for case in load("headers/chain.json"):
            with self.subTest(case["name"]):
                parsed = [headers.parse_header(h) for h in case["headers_hex"]]
                expect = case["expect"]
                if case["check"] == "work_only":
                    stored, branch = parsed[1:], [headers.parse_header(h) for h in case["branch_hex"]]
                    chosen = branch
                    if expect["accepted"]:
                        sw, bw = headers.accept_branch(stored, branch)
                        self.assertEqual((str(sw), str(bw)), (case["stored_work"], case["branch_work"]))
                    else:
                        with self.assertRaises(errors.HeaderError) as ctx:
                            headers.accept_branch(stored, branch)
                        self.assertEqual(ctx.exception.reason, expect["reason"])
                        self.assertEqual(str(headers.branch_work(stored)), case["stored_work"])
                        self.assertEqual(str(headers.branch_work(branch)), case["branch_work"])
                        chosen = stored
                    self.assertEqual(case["first_height"] + len(chosen), expect["tip_height"])
                    self.assertEqual(chosen[-1].hash, expect["tip_hash"])
                    continue
                call = lambda: headers.check_headers(parsed, case["network"], case["check"])
                if expect["valid"]:
                    self.assertTrue(call())
                else:
                    with self.assertRaises(errors.HeaderError) as ctx:
                        call()
                    self.assertEqual(ctx.exception.reason, expect["reason"])

    def test_median_time_past(self):
        class Fake(object):
            def __init__(self, time):
                self.time = time
        self.assertEqual(headers.median_time_past([Fake(t) for t in range(1, 21)]), 15)
        self.assertEqual(headers.median_time_past([Fake(5)]), 5)


class TestProofs(VectorCase):
    def test_proofs(self):
        for case in load("proofs/tsc.json"):
            with self.subTest(case["name"]):
                header = headers.parse_header(case["header_hex"])
                call = lambda: merkle.verify(case["proof"], case["txid"], header)
                if case["valid"]:
                    self.assertEqual(call(), case["index"])
                else:
                    exc = self.assert_raises_named(case, call)
                    self.assertEqual(exc.reason, case["reason"])


class TestAmounts(VectorCase):
    def test_rounding(self):
        for case in load("amounts/rounding.json"):
            with self.subTest(case["name"]):
                self.assertEqual(amounts.sats_for(Decimal(case["fiat"]), Decimal(case["rate"])),
                                 case["expected_sats"])

    def test_tolerance(self):
        for case in load("amounts/tolerance.json"):
            with self.subTest(case["name"]):
                fiat, rate = Decimal(case["fiat"]), Decimal(case["rate"])
                expected = amounts.sats_for(fiat, rate)
                threshold = amounts.threshold_sats(fiat, rate, Decimal(case["tolerance"]))
                self.assertEqual(expected, case["expected_sats"])
                self.assertEqual(threshold, case["threshold_sats"])
                self.assertEqual(amounts.outcome(case["received_sats"], expected, threshold),
                                 case["outcome"])


def when(text):
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)


MEMPOOL_FAMILIES = {False: ("bsva", "bananablocks"), True: ("bsva", "bitails")}


class Harness(object):
    """Replays the events of one lifecycle case (see vectors/lifecycle/README.md)."""

    def __init__(self, case):
        s = case["settings"]
        self.settings = s
        self.test_mode = s["test_mode"]
        self.expires_at = when(s["expires_at"])
        self.monitoring_ends_at = when(s["monitoring_ends_at"])
        self.state = {"status": "new", "exception": "none", "held": "none",
                      "odoo_target": "draft", "accepted_at": None, "settled_at": None,
                      "pos_closed": False}
        self.outputs = {}
        self.tip = self.expiry_height = s["issued_height"]

    def confirmations(self, out):
        height = out["block_height"]
        return self.tip - height + 1 if height is not None and height <= self.tip else 0

    def of_txid(self, txid):
        return [o for o in self.outputs.values() if o["txid"] == txid]

    def counted_now(self):
        return [o for o in self.outputs.values() if o["counted"] and not o["gone"]]

    def apply(self, event, at):
        kind, data = event["kind"], event["data"]
        if kind == "tip":
            self.tip = data["height"]
        elif kind == "output_listed":
            name = "%s:%s" % (data["txid"], data["vout"])
            if name in self.outputs:
                out = self.outputs[name]
                out["families"].add(data["family"])
                out["gone_seen_at"], out["gone"] = None, False
            else:
                mined = "height" in data
                self.outputs[name] = {
                    "txid": data["txid"], "vout": data["vout"], "sats": data["sats"],
                    "first_listed_at": at, "families": set([data["family"]]),
                    "first_mined": mined,
                    "final": True if mined else data.get("final", True),
                    "raw_ok": data.get("raw_ok", True), "coinbase": data.get("coinbase", False),
                    "double_spend_state": "skipped" if (self.test_mode or mined) else "pending",
                    "on_time": at <= self.expires_at or (mined and data["height"] <= self.expiry_height),
                    "counted": False, "counted_at_settlement": False, "gone": False,
                    "block_height": None, "gone_seen_at": None}
        elif kind == "finality":
            for out in self.of_txid(data["txid"]):
                out["final"] = data["final"]
        elif kind == "output_mined":
            if data["proof_ok"]:
                assert data["height"] <= self.tip
                for out in self.of_txid(data["txid"]):
                    out["block_height"] = data["height"]
                    out["gone_seen_at"], out["gone"] = None, False
        elif kind == "unmined":
            for out in self.of_txid(data["txid"]):
                out["block_height"] = None
        elif kind == "double_spend":
            for out in self.of_txid(data["txid"]):
                out["double_spend_state"] = data["state"]
        elif kind == "gone_observed":
            for out in self.of_txid(data["txid"]):
                if out["gone_seen_at"] is None:
                    out["gone_seen_at"] = at
                elif at - out["gone_seen_at"] >= datetime.timedelta(minutes=10):
                    out["gone"] = True
        elif kind == "pos_closed":
            self.state["pos_closed"] = True
        elif kind == "merchant":
            self.merchant(data["action"], at)
        elif kind != "time":
            raise AssertionError("unknown event kind %s" % kind)

    def merchant(self, action, at):
        st = self.state
        if action == "mark_settled":
            assert st["status"] in ("new", "processing", "expired", "invalid")
            st.update(status="settled", exception="marked", held="none", accepted_at=at,
                      settled_at=at, odoo_target="done")
            in_c = set(id(o) for o in self.counted_now())
            for out in self.outputs.values():
                out["counted_at_settlement"] = id(out) in in_c
        elif action == "mark_invalid":
            assert st["status"] in ("new", "processing", "expired") or (
                st["status"] == "settled" and st["exception"] == "marked")
            st.update(status="invalid", exception="marked", held="none", accepted_at=at,
                      odoo_target="error")
        else:
            raise AssertionError("unknown action %s" % action)

    def count(self):
        pair = set(MEMPOOL_FAMILIES[self.test_mode])
        for out in self.outputs.values():
            if out["counted"] or not out["raw_ok"] or out["gone"] or out["double_spend_state"] == "conflict":
                continue
            if out["block_height"] is not None:
                ok = len(out["families"]) >= 2
            else:
                ok = (not out["first_mined"]) and out["final"] and pair <= out["families"]
            if ok:
                out["counted"] = True

    def snapshot(self):
        outs = tuple(lifecycle.OutputSnapshot(
            o["txid"], o["vout"], o["sats"], o["first_listed_at"], o["on_time"],
            frozenset(o["families"]), o["raw_ok"], o["final"], o["coinbase"], o["double_spend_state"],
            self.confirmations(o), o["counted"], o["counted_at_settlement"], o["gone"])
            for o in self.outputs.values())
        st, s = self.state, self.settings
        return lifecycle.InvoiceSnapshot(
            st["status"], st["exception"], st["held"], st["odoo_target"], st["accepted_at"],
            st["settled_at"], self.expires_at, self.monitoring_ends_at, s["expected_sats"],
            s["threshold_sats"], s["speed_policy"], st["pos_closed"], self.test_mode, outs)

    def step(self, event, at):
        self.apply(event, at)
        if at < self.expires_at:
            self.expiry_height = self.tip
        self.count()
        result = lifecycle.evaluate(self.snapshot(), at)
        previous = self.state["status"]
        self.state.update(status=result.status, exception=result.exception, held=result.held,
                          odoo_target=result.odoo_target)
        if result.status == "settled" and previous != "settled":
            self.state["settled_at"] = at
        for name in result.settled_outputs:
            self.outputs[name]["counted_at_settlement"] = True
        return result


class TestLifecycle(VectorCase):
    def test_cases(self):
        cases = load("lifecycle/cases.json")
        self.assertEqual(len(cases), 45)
        for case in cases:
            with self.subTest(case["name"]):
                harness = Harness(case)
                expect = dict((e["after_event"], e) for e in case["expect"])
                for index, event in enumerate(case["events"]):
                    result = harness.step(event, when(event["at"]))
                    want = expect.get(index)
                    if want is None:
                        continue
                    label = "%s after event %d" % (case["name"], index)
                    for key in ("status", "exception", "held", "odoo_target", "watching", "delayed"):
                        self.assertEqual(getattr(result, key), want[key], "%s: %s" % (label, key))
                    self.assertEqual(sorted(result.settled_outputs),
                                     sorted(want.get("settled_outputs", [])), label)
                self.assertEqual(sorted(expect), sorted(set(expect) & set(range(len(case["events"])))))


if __name__ == "__main__":
    unittest.main()
