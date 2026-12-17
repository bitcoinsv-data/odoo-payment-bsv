import json
import logging
from datetime import timedelta
from types import SimpleNamespace

from odoo import api, fields, models

from ..bsv_core import merkle
from ..bsv_core.errors import CoreError, HeaderError
from ..bsv_core.headers import (
    accept_branch, bits_to_target, check_headers, chain_work, median_time_past, parse_header,
)

_logger = logging.getLogger(__name__)

# Headers kept and fetched by the first sync: 4,032 on main, 50 on test.
FIRST_SYNC = {"main": 4032, "test": 50}
# How far below the stored tip a reorganisation is looked for first.
REORG_DEPTH = {"main": 144, "test": 20}
RANGE_MAX = 2016
FALLBACK_HEADERS = 10
BITAILS_EVERY = timedelta(minutes=10)
RUN_PACE = timedelta(seconds=50)
TIP_MEMORY = timedelta(minutes=15)
TIP_FAMILIES = {
    "main": ("bsva", "bananablocks", "bitails"),
    "test": ("bsva", "bitails"),
}
FLOOR_ALERT = "Header check failed. Update the module."


def _check(headers, network, prev=None, below_targets=()):
    """All header rules except the link to older headers of a longer list."""
    return check_headers(headers, network, "full", prev, below_targets)


class PaymentBsvChain(models.Model):
    _name = "payment.bsv.chain"
    _description = "Bitcoin SV chain state"
    _rec_name = "network"

    _network_unique = models.Constraint("UNIQUE(network)")

    network = fields.Selection([("main", "Main"), ("test", "Test")], required=True)
    agreed_height = fields.Integer()
    agreed_hash = fields.Char()
    agreed_mtp = fields.Integer()
    synced = fields.Boolean()
    floor_tripped = fields.Boolean()
    last_ok_bsva = fields.Datetime()
    last_ok_bananablocks = fields.Datetime()
    last_ok_bitails = fields.Datetime()
    last_run_at = fields.Datetime()
    last_ok_at = fields.Datetime()
    last_reorg_at = fields.Datetime()
    last_cron_ok_at = fields.Datetime()
    wake_claimed_at = fields.Datetime()
    daily_run_at = fields.Datetime()
    refunds_checked_at = fields.Datetime()
    tips_json = fields.Text(help="The last tip each family reported.")

    # === HEADER STORE === #

    def _headers(self):
        return self.env["payment.bsv.header"].sudo()

    def _tip_row(self):
        return self._headers().search([("network", "=", self.network)], order="height desc", limit=1)

    def _targets_up_to(self, height):
        """Targets of the (at most 144) stored headers ending at `height`, oldest first."""
        rows = self._headers().search(
            [("network", "=", self.network), ("height", "<=", height)],
            order="height desc", limit=144)
        return [bits_to_target(row.bits) for row in reversed(rows)]

    def _fetch_by_height(self, lo, hi):
        """Headers `lo` to `hi` one call each (Bitails). Returns the unbroken run from `lo`.

        Headers and tips use the whole call budget, so the share that address checks use can
        never take what the chain step needs.
        """
        service = self.env["payment.bsv.service"]._service_for(self.network, "bitails")
        found = {}
        for height in range(lo, hi + 1):
            if not service:
                break
            ok, raw = service._ask(lambda s: s._read_client().header_by_height(height), 1, True)
            if not ok:
                break
            found[height] = raw
        return found

    def _fetch_range(self, lo, hi):
        """Headers `lo` to `hi`, as `{height: 80 bytes}`, or None when they cannot be had."""
        if self.network == "test":
            found = self._fetch_by_height(lo, hi)
            return found if len(found) == hi - lo + 1 else None
        service = self.env["payment.bsv.service"]._service_for("main", "bananablocks")
        found = {}
        start = lo
        while start <= hi and service:
            end = min(hi, start + RANGE_MAX - 1)
            ok, raws = service._ask(lambda s: s._read_client().headers(start, end), 1, True)
            if not ok or len(raws) != end - start + 1:
                return None
            for offset, raw in enumerate(raws):
                found[start + offset] = raw
            start = end + 1
        return found if len(found) == hi - lo + 1 else None

    def _parse_run(self, raws, lo, hi):
        """Parse `raws` for heights `lo` to `hi` in order. Returns None when one is missing."""
        try:
            return [parse_header(raws[height]) for height in range(lo, hi + 1)]
        except (KeyError, CoreError):
            return None

    def _store_headers(self, headers, first_height, base_work):
        """Write headers one above the other and return the cumulative work after them."""
        work = base_work
        values = []
        for offset, header in enumerate(headers):
            work += chain_work(bits_to_target(header.bits))
            values.append({
                "network": self.network, "height": first_height + offset,
                "block_hash": header.hash, "prev_hash": header.prev_hash,
                "merkle_root": header.merkle_root, "bits": header.bits, "time": header.time,
                "chain_work": format(work, "x"),
            })
        self._headers().create(values)
        return work

    def _floor_failure(self, exc, result):
        """Note a failed header check. Only the floor rules trip the chain."""
        if exc.is_floor:
            result["floor_tripped"] = True
            _logger.warning("%s (%s)", FLOOR_ALERT, exc.reason)
        result["problems"].append("headers: %s" % exc.reason)

    def _first_sync(self, best, result):
        """Fetch and check the whole window ending at `best`, then replace the store."""
        network = self.network
        count = FIRST_SYNC[network]
        hi = best["height"]
        lo = max(0, hi - count + 1)
        raws = self._fetch_range(lo, hi)
        headers = raws and self._parse_run(raws, lo, hi)
        if not headers:
            result["problems"].append("first sync: headers not available")
            return False
        try:
            _check(headers, network)
        except HeaderError as exc:
            self._floor_failure(exc, result)
            return False
        earlier_store = bool(self._tip_row() or self.agreed_height)
        self._headers().search([("network", "=", network)]).unlink()
        self._store_headers(headers, lo, 0)
        self._drop_orphaned_proofs(lo)
        if earlier_store:
            # The store was rebuilt, so what the checks learned about gone outputs is not safe.
            self.last_reorg_at = fields.Datetime.now()
        result["checked"] = True
        return True

    def _drop_orphaned_proofs(self, lowest):
        """Outputs proven in a block at or above `lowest` that is not stored lose their proof."""
        outputs = self.env["payment.bsv.output"].sudo().search([
            ("block_hash", "!=", False), ("block_height", ">=", lowest),
            ("invoice_id.network", "=", self.network)])
        if not outputs:
            return
        stored = set(self._headers().search([
            ("network", "=", self.network), ("block_hash", "in", outputs.mapped("block_hash"))
        ]).mapped("block_hash"))
        outputs.filtered(lambda o: o.block_hash not in stored).write(
            {"block_hash": False, "block_height": 0, "confirmations": 0})

    def _extend(self, best, stored_tip, result):
        """Add the headers between the stored tip and `best` (one batch)."""
        network = self.network
        lo = stored_tip.height + 1
        hi = best["height"]
        raws = self._fetch_range(lo, hi)
        if raws is None and network == "main":
            raws = self._fetch_by_height(lo, min(hi, lo + FALLBACK_HEADERS - 1))
            hi = lo + len(raws) - 1
        headers = raws and self._parse_run(raws, lo, hi)
        if not headers:
            result["problems"].append("headers: not available")
            return
        try:
            _check(headers, network, SimpleNamespace(hash=stored_tip.block_hash),
                   self._targets_up_to(stored_tip.height))
        except HeaderError as exc:
            if exc.reason == "link" and exc.index == 0:
                self._reorg(best, stored_tip, result)
                return
            self._floor_failure(exc, result)
            return
        self._store_headers(headers, lo, int(stored_tip.chain_work, 16))
        result["checked"] = True

    def _reorg(self, best, stored_tip, result):
        """The next header does not link: look for the fork and take the heavier branch."""
        network = self.network
        headers_model = self._headers()
        first = headers_model.search([("network", "=", network)], order="height asc", limit=1)
        hi = best["height"]
        lows = [max(first.height, stored_tip.height - REORG_DEPTH[network] + 1), first.height]
        fork_row = None
        parsed = {}
        for lo in dict.fromkeys(lows):
            raws = self._fetch_range(lo, hi)
            if raws is None:
                result["problems"].append("reorg: headers not available")
                return
            parsed = {}
            for height, raw in raws.items():
                try:
                    parsed[height] = parse_header(raw)
                except CoreError:
                    result["problems"].append("reorg: bad header")
                    return
            stored = headers_model.search(
                [("network", "=", network), ("height", ">=", lo), ("height", "<=", stored_tip.height)],
                order="height desc")
            for row in stored:
                if row.height in parsed and parsed[row.height].hash == row.block_hash:
                    fork_row = row
                    break
            if fork_row:
                break
        if not fork_row:
            # Deeper than the stored window: start again with a new first sync.
            headers_model.search([("network", "=", network)]).unlink()
            self.synced = False
            self.last_reorg_at = fields.Datetime.now()
            result["reorg"] = True
            result["problems"].append("reorg: fork below the stored window")
            return
        branch = [parsed[h] for h in range(fork_row.height + 1, hi + 1) if h in parsed]
        if len(branch) != hi - fork_row.height:
            result["problems"].append("reorg: headers not complete")
            return
        try:
            _check(branch, network, SimpleNamespace(hash=fork_row.block_hash),
                   self._targets_up_to(fork_row.height))
        except HeaderError as exc:
            self._floor_failure(exc, result)
            return
        old_rows = headers_model.search(
            [("network", "=", network), ("height", ">", fork_row.height)], order="height asc")
        try:
            accept_branch([SimpleNamespace(bits=row.bits) for row in old_rows], branch)
        except HeaderError as exc:
            result["problems"].append("reorg: %s" % exc.reason)
            return
        gone = old_rows.mapped("block_hash")
        old_rows.unlink()
        self._store_headers(branch, fork_row.height + 1, int(fork_row.chain_work, 16))
        outputs = self.env["payment.bsv.output"].sudo().search([("block_hash", "in", gone)])
        outputs.write({"block_hash": False, "block_height": 0, "confirmations": 0})
        self.last_reorg_at = fields.Datetime.now()
        result["reorg"] = True
        result["checked"] = True

    # === TIPS AND THE AGREED TIP === #

    def _read_tips(self, now, result):
        """Ask each family for its tip. Bitails is asked every 10 minutes only."""
        network = self.network
        service_model = self.env["payment.bsv.service"]
        memory = json.loads(self.tips_json or "{}")
        tips = {}
        for family in TIP_FAMILIES[network]:
            last_ok = self["last_ok_" + family]
            due = family != "bitails" or not last_ok or last_ok <= now - BITAILS_EVERY
            if due:
                tip = service_model._tip(network, family, full_budget=True)
                if tip:
                    tips[family] = tip
                    self["last_ok_" + family] = now
                    memory[family] = dict(tip, at=fields.Datetime.to_string(now))
                else:
                    result["problems"].append("tip: %s does not answer" % family)
                    result["unanswered"].append(family)
                    memory.pop(family, None)
                continue
            # Not asked on purpose: the last tip counts while it is young.
            kept = memory.get(family)
            if kept and fields.Datetime.to_datetime(kept["at"]) >= now - TIP_MEMORY:
                tips[family] = {"height": kept["height"], "hash": kept["hash"]}
        self.tips_json = json.dumps(memory)
        return tips

    def _agree(self, tips, now):
        """Second-highest of the tips that are on the stored chain. True when set."""
        headers_model = self._headers()
        heights = []
        for tip in tips.values():
            row = headers_model.search(
                [("network", "=", self.network), ("block_hash", "=", tip["hash"])], limit=1)
            if row:
                heights.append(row.height)
        if len(heights) < 2:
            return False
        agreed_height = sorted(heights, reverse=True)[1]
        rows = headers_model.search(
            [("network", "=", self.network), ("height", "<=", agreed_height),
             ("height", ">", agreed_height - 11)], order="height asc")
        if not rows or rows[-1].height != agreed_height:
            return False
        self.write({
            "agreed_height": agreed_height, "agreed_hash": rows[-1].block_hash,
            "agreed_mtp": median_time_past(list(rows)), "synced": True, "last_ok_at": now,
        })
        return True

    def _step(self, force=False):
        """One chain step: tips, headers and the agreed tip.

        Skips when another run holds the row or the last run is under 50 seconds old (unless
        `force`). The caller commits. Returns a dict with `ran`, `agreed`, `delayed`,
        `floor_tripped`, `reorg`, `problems` and `unanswered` (the families asked for their
        tip that gave none).
        """
        self.ensure_one()
        result = {"network": self.network, "ran": False, "agreed": False, "delayed": True,
                  "floor_tripped": self.floor_tripped, "reorg": False, "checked": False,
                  "problems": [], "unanswered": []}
        if not self.try_lock_for_update():
            result["skipped"] = "locked"
            return result
        now = fields.Datetime.now()
        if not force and self.last_run_at and self.last_run_at > now - RUN_PACE:
            result["skipped"] = "recent"
            return result
        result["ran"] = True
        self.last_run_at = now
        tips = self._read_tips(now, result)
        if tips:
            best = max(tips.values(), key=lambda tip: tip["height"])
            stored_tip = self._tip_row()
            window = FIRST_SYNC[self.network]
            missing = best["height"] - stored_tip.height
            if not stored_tip or missing > window:
                self._first_sync(best, result)
            elif missing > 0:
                self._extend(best, stored_tip, result)
        if result["checked"]:
            result["floor_tripped"] = False
        if result["floor_tripped"] != self.floor_tripped:
            self.floor_tripped = bool(result["floor_tripped"])
        if self._tip_row() and tips:
            result["agreed"] = self._agree(tips, now)
        result["delayed"] = not result["agreed"]
        return result

    @api.model
    def _prune_headers(self, network):
        """Delete headers older than the window."""
        chain = self.sudo().search([("network", "=", network)], limit=1)
        if not chain or not chain.agreed_height:
            return 0
        keep_from = chain.agreed_height - FIRST_SYNC[network] + 1
        lowest = self.env["payment.bsv.invoice"].sudo().search(
            [("network", "=", network), ("watching", "=", True), ("issued_height", ">", 0)],
            order="issued_height asc", limit=1)
        if lowest:
            keep_from = min(keep_from, lowest.issued_height)
        old = self._headers().search([("network", "=", network), ("height", "<", keep_from)])
        count = len(old)
        old.unlink()
        return count

    # === MERKLE PROOFS === #

    def _stored_header_for(self, folded):
        """The stored header a folded proof points to, or None."""
        headers_model = self._headers()
        network = self.network
        target, kind = folded.target, folded.target_type
        if kind == "merkleRoot":
            if target != folded.root:
                return None
            return headers_model.search(
                [("network", "=", network), ("merkle_root", "=", folded.root)],
                order="height desc", limit=1) or None
        if kind == "header":
            try:
                header = parse_header(target)
            except CoreError:
                return None
            if header.merkle_root != folded.root:
                return None
            target = header.hash
        row = headers_model.search([("network", "=", network), ("block_hash", "=", target)], limit=1)
        return row if row and row.merkle_root == folded.root else None

    def _prove(self, txid):
        """Find a Merkle proof for `txid` that folds to a stored header.

        Asks the families in the source order. A proof that does not parse, does not fold or
        points to no stored header counts as no answer and the next family is asked.
        Returns `{block_hash, block_height, confirmations, index, coinbase_position}` or None.
        """
        self.ensure_one()
        if self.floor_tripped:
            return None
        for _family, proof in self.env["payment.bsv.service"]._proof_answers(self.network, txid):
            try:
                folded = merkle.fold(proof, txid)
            except CoreError:
                continue
            row = self._stored_header_for(folded)
            if not row:
                continue
            height = row.height
            confirmations = self.agreed_height - height + 1 if height <= self.agreed_height else 0
            return {
                "block_hash": row.block_hash, "block_height": height,
                "confirmations": confirmations, "index": folded.index,
                "coinbase_position": folded.index == 0,
            }
        return None
