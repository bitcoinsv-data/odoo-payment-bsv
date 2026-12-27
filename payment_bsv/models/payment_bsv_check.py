"""The check procedure: finds payments, counts them and moves the status."""

import json
import logging
from datetime import timedelta
from types import SimpleNamespace

import psycopg2.errors

from odoo import SUPERUSER_ID, api, fields, models

from ..bsv_core import broadcaster as core_broadcaster
from ..bsv_core import lifecycle
from ..bsv_core import tx as core_tx
from ..bsv_core.address import address_from_hash160, script_for_address, script_for_hash160
from ..bsv_core.errors import CoreError, TooLarge
from ..bsv_core.finality import is_final
from .payment_bsv_chain import RUN_PACE
from .payment_bsv_notify import CLOSED
from .payment_bsv_service import NO_BUDGET

_logger = logging.getLogger(__name__)

MAX_OUTPUTS = 50
GONE_GAP = timedelta(minutes=10)
DAILY_GAP = timedelta(hours=24)
# After the end of monitoring a payment is watched until a check gets every answer. When a data
# service stays away or a block has no proof, one answer is enough this much later.
WATCH_EXTRA = timedelta(days=7)
# How often a settled payment is given to Odoo's processing when it fails there.
PROCESSING_TRIES = 4
# How long Odoo tries to record a transaction that is done.
POST_PROCESSING_TIME = timedelta(days=1)
CRON_LIMIT = 100
ADDRESS_BATCH = 20
DOUBLE_SPEND_MAX_SUBMITS = 3
# A refused transaction is asked again at most once a minute.
DOUBLE_SPEND_RECHECK_SECONDS = 60
# Families that see unconfirmed transactions, per network.
MEMPOOL_AWARE = {"main": ("bsva", "bananablocks"), "test": ("bsva", "bitails")}
HISTORY_FAMILIES = {"main": ("bsva", "bananablocks"), "test": ("bsva", "bitails")}
# The answer a payment counts for a family that was not asked because nothing needed it.
EMPTY_ENTRY = {
    "answered": True, "confirmed": [], "unconfirmed": [], "confirmed_error": "",
    "unconfirmed_error": "", "unconfirmed_reliable": False, "next_page": False,
}
# GorillaPool first, then BSV Association EU.
BROADCASTER_ORDER = ("arc_gp", "arc_bsva_eu")
BEFORE_ISSUE_LOG = "Output %s:%s on %s is older than the address was. It was not counted."
CONCURRENCY_ERRORS = (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable)


def _asked_at(entries, when):
    """Copies of history entries that keep `when`, the time their answer was asked for."""
    if not entries:
        return entries
    return {address: dict(entry, asked_at=when) for address, entry in entries.items()}


class PaymentBsvInvoice(models.Model):
    _inherit = "payment.bsv.invoice"

    # === ENTRY POINTS === #

    @api.model
    def _cron_check(self):
        """Scheduled action: check the due payments, the ones open payment pages polled first."""
        self._bsv_run()
        return True

    def _bsv_poll(self):
        """A page poll: make this payment due now and wake the scheduled check.

        A payment that is due already keeps its place in line. The poll never runs the check
        and never waits for a row: a row that another transaction holds is skipped, and the
        next poll tries again. The scheduled check is woken at most once every 10 seconds for
        each network. Returns True when the poll woke the check.
        """
        self.ensure_one()
        if not self.watching:
            return False
        try:
            with self.env.registry.cursor() as cr:
                cr.execute(
                    "UPDATE payment_bsv_invoice SET next_check_at = LEAST(next_check_at, %s) "
                    "WHERE id IN (SELECT id FROM payment_bsv_invoice WHERE id = %s AND watching "
                    "FOR NO KEY UPDATE SKIP LOCKED)", (fields.Datetime.now(), self.id))
        except CONCURRENCY_ERRORS:
            pass  # The next poll makes it due.
        return self._bsv_claim_wake()

    def _bsv_claim_wake(self):
        """Take the 10-second wake slot of this payment's network and wake the scheduled check.

        The chain row is skipped when another transaction holds it, so the poll never waits.
        The trigger is committed with the slot, and Odoo's cron workers wake at once.
        """
        try:
            with self.env.registry.cursor() as cr:
                cr.execute(
                    "UPDATE payment_bsv_chain SET wake_claimed_at = (now() AT TIME ZONE 'UTC') "
                    "WHERE id IN (SELECT id FROM payment_bsv_chain WHERE network = %s "
                    "AND (wake_claimed_at IS NULL OR wake_claimed_at < "
                    "(now() AT TIME ZONE 'UTC') - interval '10 seconds') FOR UPDATE SKIP LOCKED) "
                    "RETURNING id", (self.network,))
                claimed = bool(cr.fetchone())
                if claimed:
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env.ref("payment_bsv.ir_cron_bsv_check")._trigger()
        except CONCURRENCY_ERRORS:
            claimed = False
        self.env.invalidate_all()
        return claimed

    # === THE RUN === #

    @api.model
    def _bsv_networks(self):
        """Networks that need a chain step: a provider has a wallet key on the network of its mode
        (a main key in live mode, a test key in test mode), or a payment is watched.

        The step of the scheduled check also makes the first header sync of such a network, so
        payments can start without a click on Test Connection.
        """
        networks = set()
        for provider in self.env["payment.provider"].sudo().search(
                [("code", "=", "bsv"), ("bsv_key_id", "!=", False)]):
            network = "main" if provider.is_live else "test"
            if provider.bsv_key_id.network == network:
                networks.add(network)
        for network in ("main", "test"):
            if self.sudo().search_count([
                    ("watching", "=", True), ("network", "=", network)], limit=1):
                networks.add(network)
        # A refund that was approved or sent is checked against the header store of its network.
        for claim in self.env["payment.bsv.refund"].sudo().search([
                ("state", "in", ("approved", "sent"))]):
            networks.add(claim.invoice_id.network)
        return [network for network in ("main", "test") if network in networks]

    @api.model
    def _bsv_run(self, networks=None):
        """Run the check procedure: per network, the due payments, the longest due first.

        The run reports the due invoices it could not take as remaining, so Odoo runs the job
        again at once until every due invoice was checked.
        """
        cron = self.env["ir.cron"]
        run_start = fields.Datetime.now()
        done_networks = []
        out_of_time = False
        left_over = 0
        allowed = self._bsv_networks()
        for network in [n for n in (networks or allowed) if n in allowed]:
            if out_of_time:
                break
            chain = self.env["payment.bsv.chain"].sudo().search([("network", "=", network)], limit=1)
            if not chain:
                continue
            # Odoo may call the job again after a time-out: look at the clock before any call.
            if not cron._commit_progress():
                out_of_time = True
                break
            done_networks.append(network)
            try:
                step = self._bsv_chain_step(chain)
            except CONCURRENCY_ERRORS:
                # A page poll committed its wake slot on the chain row meanwhile: the step is
                # left to the next run, as when another run holds the row.
                cron._rollback_progress()
                self.env.invalidate_all()
                step = {"ran": False, "skipped": "locked", "agreed": False}
            time_left = cron._commit_progress()
            self.env.invalidate_all()
            if not time_left:
                out_of_time = True
                break
            if not chain.synced or not chain.agreed_height:
                continue
            invoices = self._bsv_select(network, run_start)
            if not invoices:
                continue
            due = len(invoices)
            if due >= CRON_LIMIT:
                due = self.sudo().search_count(self._bsv_due_domain(network, run_start))
            cron._commit_progress(remaining=left_over + due)
            left_over += due - len(invoices)
            answers = self._bsv_read_history(network, invoices)
            # End the snapshot the history read opened, so the first lock below starts a new one.
            time_left = cron._commit_progress()
            for invoice in invoices:
                if not time_left:
                    out_of_time = True
                    break
                try:
                    locked = invoice.try_lock_for_update(allow_referencing=True)
                except CONCURRENCY_ERRORS:
                    cron._rollback_progress()
                    self.env.invalidate_all()
                    locked = False
                if not locked:
                    time_left = cron._commit_progress(processed=1)
                    continue
                # Read the payment again: it can have changed before the lock.
                self.env.invalidate_all()
                invoice._bsv_check_guarded(chain, answers, run_start, step)
                time_left = cron._commit_progress(processed=1)
                self.env.invalidate_all()
        self._bsv_cron_tail(done_networks, health_only=out_of_time)

    def _bsv_chain_step(self, chain):
        """Tips, headers and the agreed tip for one network."""
        was_tripped = chain.floor_tripped
        step = chain._step()
        if chain.floor_tripped and not was_tripped:
            _logger.warning("Header check failed. Update the module.")
        return step

    @api.model
    def _bsv_due_domain(self, network, run_start):
        """The invoices of a network the scheduled check is due to look at."""
        return [("watching", "=", True), ("network", "=", network), ("next_check_at", "<=", run_start)]

    @api.model
    def _bsv_select(self, network, run_start):
        """The invoices this run checks: the longest due first. A page poll makes its payment due
        at once, behind the ones that were due before."""
        return self.sudo().search(
            self._bsv_due_domain(network, run_start), order="next_check_at, id", limit=CRON_LIMIT)

    @api.model
    def _bsv_read_history(self, network, invoices):
        """The address history of every selected invoice, 20 addresses per call.

        Each entry keeps the time its answer was asked for, so a payment is timed by the read
        that listed it and not by the later check of its invoice.

        On the test network Bitails reads one address per call, from a small daily allowance.
        It is asked only for a payment it can still help: one with an output that is not counted
        yet, a transaction still to be read, a transaction WhatsOnChain lists that the payment
        does not know yet, or a WhatsOnChain answer that cannot be relied on. For any other
        payment its answer counts as empty.
        """
        service_model = self.env["payment.bsv.service"].sudo()
        merged = {family: {} for family in HISTORY_FAMILIES[network]}
        for start in range(0, len(invoices), ADDRESS_BATCH):
            chunk = invoices[start:start + ADDRESS_BATCH]
            if network == "test":
                asked = fields.Datetime.now()
                first = service_model._history_family(network, "bsva", chunk.mapped("address"))
                quiet = chunk.filtered(lambda invoice: not invoice._bsv_needs_bitails(first))
                second = {invoice.address: dict(EMPTY_ENTRY) for invoice in quiet}
                ask = (chunk - quiet).mapped("address")
                second_asked = fields.Datetime.now()
                if ask:
                    second.update(service_model._history_family(network, "bitails", ask) or {})
                answers = {"bsva": _asked_at(first, asked), "bitails": _asked_at(second, second_asked)}
            else:
                asked = fields.Datetime.now()
                answers = {
                    family: _asked_at(entries, asked) for family, entries in
                    service_model._history(network, chunk.mapped("address")).items()}
            for family, entries in answers.items():
                if entries:
                    merged[family].update(entries)
        return merged

    def _bsv_needs_bitails(self, answers):
        """Whether the Bitails history can still help this payment on the test network.

        It cannot when WhatsOnChain reliably lists only transactions the payment already knows,
        every output is counted or never counts, and no listed transaction is still waited for.
        An output that drops out of the listings is followed with the Bitails status call, which
        needs no history and gives the block height for the proof.
        """
        self.ensure_one()
        entry = (answers or {}).get(self.address)
        if not (entry and entry.get("answered") and entry.get("unconfirmed_reliable")
                and not entry.get("next_page")):
            return True
        listed = {item["txid"] for item in entry.get("confirmed") or []}
        listed |= set(entry.get("unconfirmed") or [])
        known = set(self.output_ids.mapped("txid")) | set((self.other_txids or "").split())
        known |= set(filter(None, (self.large_txids or "").split(",")))
        unknown = listed - known
        if unknown:
            # Refund transactions are never read as payments.
            refunds = set(self.env["payment.bsv.refund"].sudo().search(
                [("txid", "in", list(unknown))]).mapped("txid"))
            if unknown - refunds:
                return True
        if self.output_ids.filtered(lambda o: not o.counted and not o.before_issue and not o.gone):
            return True
        # A transaction still to be read, unless it has dropped out of the listings.
        return any(len(item) < 4 for item in self._bsv_unfetched().values())

    def _bsv_check_guarded(self, chain, answers, run_start, step):
        """Check one invoice. An error rolls back that invoice only."""
        self.ensure_one()
        now = fields.Datetime.now()
        try:
            with self.env.cr.savepoint():
                self._bsv_check_one(chain, answers, now, run_start, step)
            self.env["ir.cron"]._commit_progress()
        except CONCURRENCY_ERRORS:
            _logger.info("Payment %s is busy and is checked again later.", self.reference)
        except Exception as exc:  # noqa: BLE001 - the run must go on with the next payment
            _logger.exception("Checking Bitcoin SV payment %s failed.", self.reference)
            self.env.invalidate_all()
            self.write({"delayed": True, "delayed_reason": "check failed: %s" % type(exc).__name__})

    def _bsv_cron_tail(self, networks, health_only=False):
        """Refund claims, the daily step and the health mark.

        The refund claims of a network are checked when their last check is 50 seconds old or
        more, so the runs that page polls wake check only the payments. When the run is out of
        time only the health mark is written. The marks on the chain rows are written with
        `_bsv_mark_chains`.
        """
        now = fields.Datetime.now()
        if not health_only:
            chain_model = self.env["payment.bsv.chain"].sudo()
            check_open = getattr(self.env["payment.bsv.refund"].sudo(), "_bsv_check_open", None)
            paced = []
            for network in networks:
                chain = chain_model.search([("network", "=", network)], limit=1)
                if chain and not (chain.refunds_checked_at and chain.refunds_checked_at > now - RUN_PACE):
                    paced.append(network)
            if paced:
                self._bsv_mark_chains(paced, {"refunds_checked_at": now})
                if check_open:
                    check_open(paced)
            for network in networks:
                chain = chain_model.search([("network", "=", network)], limit=1)
                if chain and (not chain.daily_run_at or chain.daily_run_at < now - DAILY_GAP):
                    self._bsv_daily_step(chain, now)
        self._bsv_mark_chains(networks, {"last_cron_ok_at": now})

    @api.model
    def _bsv_mark_chains(self, networks, values):
        """Write `values` on the chain rows of `networks` in a short transaction of its own.

        A page poll commits its wake slot on a chain row at any time, and a write in a
        transaction that started before that commit fails. So the write starts a new transaction
        right before it and commits at once. A write that still meets such a commit is tried
        once more, then left to the next run. Returns True when it was written.
        """
        cron = self.env["ir.cron"]
        for _attempt in range(2):
            cron._commit_progress()
            try:
                self.env["payment.bsv.chain"].sudo().search(
                    [("network", "in", list(networks))]).write(values)
                self.env.flush_all()
                cron._commit_progress()
                return True
            except CONCURRENCY_ERRORS:
                cron._rollback_progress()
                self.env.invalidate_all()
        _logger.info("The chain rows are busy. The next run writes %s.", ", ".join(sorted(values)))
        return False

    def _bsv_daily_step(self, chain, now):
        """Prune headers, delete old rates and read the Broadcaster policies again."""
        chain._prune_headers(chain.network)
        self.env["payment.bsv.rate"].sudo()._gc_old_rates()
        self.env["payment.bsv.raw.cache"].sudo()._gc_old()
        if chain.network == "main":
            # Ends the transaction before the outside calls.
            self.env["ir.cron"]._commit_progress()
            services = self.env["payment.bsv.service"].sudo().search([
                ("kind", "=", "broadcaster"), ("network", "=", "main"), ("active", "=", True)])
            for service in services:
                ok, policy = service._ask(
                    lambda s: core_broadcaster.get_policy(s._transport(), s.base_url))
                if ok:
                    service._store_policy(policy)
        self._bsv_mark_chains([chain.network], {"daily_run_at": now})

    # === ONE INVOICE === #

    def _bsv_check_one(self, chain, answers, now, run_start, step):
        """The checks for one locked invoice."""
        self.ensure_one()
        network = self.network
        listing = self._bsv_listing(answers)
        reasons = []
        notes = set()
        if not set(HISTORY_FAMILIES[network]) <= listing.answered:
            reasons.append("only one data service answered")
        if step.get("ran") and not step.get("agreed"):
            reasons.append("the chain data is not up to date")
        if listing.more_pages:
            if "pages" not in self._bsv_told():
                notes.add("pages")
            reasons.append("too many transactions at this address")
        self._bsv_first_answer(listing)
        self._bsv_first_answer_after_the_end(listing)
        self._bsv_new_outputs(chain, listing, now, run_start, notes)
        self._bsv_recheck_final(chain, listing)
        self._bsv_status_of_unlisted(chain, listing, run_start)
        self._bsv_prove(chain, listing)
        self._bsv_count(chain, listing, now)
        self._bsv_store_families(listing)
        self._bsv_double_spend(chain)
        self._bsv_gone(chain, listing, now, run_start, notes)
        self._bsv_confirmations(chain)
        pos_closed = self._bsv_pos_closed()
        waiting = self.output_ids.filtered(
            lambda o: o.raw_ok and o.final and o.on_time and not o.counted and not o.gone
            and not o.before_issue and len(self._bsv_all_families(listing, o)) == 1)
        if waiting:
            reasons.append("waiting for a second data service")
        if self._bsv_waiting_unfetched():
            reasons.append("a listed transaction could not be read yet")
        if self.large_txids:
            reasons.append("transaction too large to check")
        self._bsv_finish(chain, listing, now, pos_closed, reasons, notes)

    # -- listing ---------------------------------------------------------------------------

    def _bsv_listing(self, answers):
        """What each family said about this invoice's address in this run.

        `listed_at` holds, for each listed transaction, the earliest time a history answer that
        lists it was asked for. `asked_at` is the time the last answer was asked for, and
        `reliable_at` the time the first of the reliable ones was, None when there is none.
        """
        seen, answered, reliable, more, asked = {}, set(), set(), False, {}
        for family, entries in answers.items():
            entry = (entries or {}).get(self.address)
            if not entry or not entry.get("answered"):
                continue
            answered.add(family)
            if entry.get("asked_at"):
                asked[family] = entry["asked_at"]
            for item in entry["confirmed"]:
                seen.setdefault(item["txid"], {})[family] = item["height"]
            if entry["unconfirmed_reliable"]:
                reliable.add(family)
                for txid in entry["unconfirmed"]:
                    seen.setdefault(txid, {}).setdefault(family, None)
            more = more or bool(entry["next_page"])
        listed_at = {}
        for txid, families in seen.items():
            times = [asked[family] for family in families if family in asked]
            if times:
                listed_at[txid] = min(times)
        listing = SimpleNamespace(
            seen=seen, answered=answered, reliable=reliable, more_pages=more,
            status_cache={}, bitails_history=None, owner=self, listed_at=listed_at,
            asked_at=max(asked.values(), default=None),
            reliable_at=min((asked[family] for family in reliable if family in asked), default=None))
        listing.families = lambda txid: self._bsv_families(listing, txid)
        return listing

    def _bsv_families(self, listing, txid):
        """Families that list `txid` (the Bitails test status call counts as a listing)."""
        families = set(listing.seen.get(txid, {}))
        if self.network == "test" and "bitails" not in families:
            status = listing.status_cache.get(txid)
            if status in ("mempool", "confirmed"):
                families.add("bitails")
        return families

    def _bsv_all_families(self, listing, out):
        """Every family that listed the output's transaction in any check, this one included."""
        stored = set(filter(None, (out.families or "").split(",")))
        return stored | listing.families(out.txid)

    def _bsv_store_families(self, listing):
        """Keep the families of each output. A family is never removed."""
        for out in self.output_ids:
            value = ",".join(sorted(self._bsv_all_families(listing, out)))
            if (out.families or "") != value:
                out.families = value

    def _bsv_height(self, listing, txid):
        """Block height any family gave for `txid`, or None when none did."""
        heights = [h for h in listing.seen.get(txid, {}).values() if h]
        return min(heights) if heights else None

    def _bsv_bitails_status(self, listing, txid):
        """Bitails transaction status (`mempool`, `confirmed`, `not_found`), asked once per run.

        A `confirmed` answer with a block height is kept in the listing as a Bitails history
        answer is, so that the transaction can be proven.
        """
        if txid in listing.status_cache:
            return listing.status_cache[txid]
        service = self.env["payment.bsv.service"].sudo()._service_for(self.network, "bitails")
        status = None
        if service:
            ok, value = service._ask(lambda s: s._read_client().tx_status(txid))
            status = value["status"] if ok else None
            if status == "confirmed" and value.get("block_height"):
                listing.seen.setdefault(txid, {})["bitails"] = value["block_height"]
        listing.status_cache[txid] = status
        return status

    def _bsv_bitails_confirmed(self, listing):
        """Confirmed history from Bitails on the main network, asked on demand once per run."""
        if listing.bitails_history is None:
            listing.bitails_history = {}
            service = self.env["payment.bsv.service"].sudo()._service_for(self.network, "bitails")
            if service:
                ok, value = service._ask(lambda s: s._read_client().address_history(self.address))
                if ok:
                    for item in value["confirmed"]:
                        listing.bitails_history[item["txid"]] = item["height"]
                        listing.seen.setdefault(item["txid"], {})["bitails"] = item["height"]
        return listing.bitails_history

    # -- in time or late --------------------------------------------------------------------

    def _bsv_first_answer(self, listing):
        """Keep the time of the first reliable answer that was asked for after expiry.

        What it lists was sent before anyone could see that the time was over: it is in time. Only
        a payment listed later is late. Until such an answer comes, a New payment does not expire.
        """
        decided_from = self.expires_at + timedelta(seconds=lifecycle.EXPIRY_GRACE_SECONDS)
        if not self.late_from and listing.reliable_at and listing.reliable_at >= decided_from:
            self.late_from = listing.asked_at

    def _bsv_in_time(self, listed_at):
        """Whether a payment first listed at `listed_at` is in time."""
        return not self.late_from or listed_at <= self.late_from

    # -- new transactions ---------------------------------------------------------

    def _bsv_new_outputs(self, chain, listing, now, run_start, notes):
        self.ensure_one()
        network = self.network
        output_model = self.env["payment.bsv.output"].sudo()
        known = set(self.output_ids.mapped("txid")) | set((self.other_txids or "").split())
        large = set((self.large_txids or "").split(","))
        self._bsv_drop_unfetched(chain, listing, now, run_start, known, large)
        new = [txid for txid in listing.seen if txid not in known and txid not in large]
        if not new:
            return
        refund_txids = set(self.env["payment.bsv.refund"].sudo().search(
            [("txid", "in", new)]).mapped("txid"))
        script = script_for_address(self.address, network)
        other = set((self.other_txids or "").split())
        unfetched = self._bsv_unfetched()
        families = self._bsv_unfetched_families()
        for txid in new:
            if txid in refund_txids:
                continue  # Refund transactions are never read as payments.
            try:
                raw = self.env["payment.bsv.service"].sudo()._raw_tx(network, txid)
            except TooLarge:
                large.add(txid)
                unfetched.pop(txid, None)
                self.large_txids = ",".join(sorted(t for t in large if t))
                notes.add("large")
                continue
            height = self._bsv_height(listing, txid)
            listed_by = set(families.get(txid, ())) | listing.families(txid)
            listed_at = listing.listed_at.get(txid, now)
            if raw is None:
                self._bsv_note_unfetched(unfetched, txid, listed_at, height)
                families[txid] = sorted(listed_by)
                continue
            try:
                tx = core_tx.parse_hex(raw)
            except CoreError:
                self._bsv_note_unfetched(unfetched, txid, listed_at, height)
                families[txid] = sorted(listed_by)
                continue
            first = unfetched.pop(txid, None)
            first_at, first_height = listed_at, height
            if first:
                first_at = fields.Datetime.to_datetime(first[0])
                first_height = min([h for h in (first[1], height) if h], default=None)
            pays = [(vout, out) for vout, out in enumerate(tx.outputs) if out.script == script]
            if not pays or self._bsv_pays_a_refund(tx):
                # A refund is never read as a payment, also when its change comes back to this
                # address.
                other.add(txid)
                continue
            mined = height is not None
            first_mined = first_height is not None
            final = True if mined else self._bsv_is_final(tx, chain)
            coinbase = core_tx.is_coinbase(tx)
            on_time = bool(self._bsv_in_time(first_at)
                           or (first_mined and first_height <= self.expiry_height))
            before_issue = self._bsv_before_issue(first_height)
            for vout, out in pays:
                if len(self.output_ids) >= MAX_OUTPUTS:
                    if "many" not in self._bsv_told():
                        notes.add("many")
                    elif not output_model.search_count(
                            [("invoice_id", "=", self.id), ("txid", "=", txid)]):
                        # Refused for the cap, and the note is there: it is not read again.
                        other.add(txid)
                    break
                if output_model.search_count([("txid", "=", txid), ("vout", "=", vout)]):
                    continue
                output_model.create({
                    "invoice_id": self.id, "txid": txid, "vout": vout, "sats": out.satoshis,
                    "first_listed_at": first_at, "first_mined": first_mined, "on_time": on_time,
                    "raw_ok": True, "coinbase": coinbase, "final": final,
                    "families": ",".join(sorted(listed_by)),
                    "double_spend_state": "skipped" if (network == "test" or mined) else "pending",
                    "before_issue": before_issue,
                })
                if before_issue:
                    _logger.warning(BEFORE_ISSUE_LOG, txid, vout, self.address)
        self.other_txids = " ".join(sorted(other)) if other else False
        self.unfetched_txids = json.dumps(unfetched, sort_keys=True) if unfetched else False
        families = {txid: fams for txid, fams in families.items() if txid in unfetched}
        self.unfetched_families = json.dumps(families, sort_keys=True) if families else False

    def _bsv_pays_a_refund(self, tx):
        """Whether a transaction is a refund the refund check has not stored.

        It pays an approved, sent or completed refund claim of this network exactly its amount
        due, as the refund check finds a refund, or it pays the address of such a claim and
        spends outputs the module recorded for the shop's own payments.
        """
        self.ensure_one()
        paid = {}
        for out in tx.outputs:
            h160 = out.script[3:23]
            if out.script == script_for_hash160(h160):
                address = address_from_hash160(h160, self.network)
                paid[address] = paid.get(address, 0) + out.satoshis
        if not paid:
            return False
        claims = self.env["payment.bsv.refund"].sudo().search([
            ("state", "in", ("approved", "sent", "done")), ("refund_address", "in", list(paid)),
            ("invoice_id.network", "=", self.network)])
        if any(paid[claim.refund_address] == int(claim.sats_due) for claim in claims):
            return True
        return bool(claims) and claims._bsv_spends_shop_outputs(tx)

    def _bsv_before_issue(self, height):
        """Whether a block height is below the height at which the address was handed out.

        An output already in such a block is old money: it is recorded and never counted.
        """
        return bool(height and self.issued_height and height < self.issued_height)

    def _bsv_unfetched_families(self):
        """The families that listed each unfetched transaction in any check: `{txid: [family]}`."""
        try:
            data = json.loads(self.unfetched_families or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _bsv_unfetched(self):
        """Listed transactions that could not be fetched yet.

        `{txid: [first listing time, height or 0]}`, then a third item (the time it was first
        missing from reliable listings) and a fourth (1, it vanished).
        """
        try:
            data = json.loads(self.unfetched_txids or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _bsv_drop_unfetched(self, chain, listing, now, run_start, known, large):
        """Update unfetched transactions: drop those known now or too large, mark those gone from the listings.

        A listing that vanished follows the rule of the gone check: both mempool-aware services
        answered reliably without it, in two runs at least 10 minutes apart.
        """
        entries = self._bsv_unfetched()
        if not entries:
            return
        reliable = self._bsv_unlisted_is_reliable(chain, listing, run_start)
        changed = False
        for txid, entry in list(entries.items()):
            if txid in known or txid in large:
                del entries[txid]
                changed = True
            elif listing.seen.get(txid) or (
                    len(entry) == 3 and self.network == "test"
                    and self._bsv_bitails_status(listing, txid) in ("mempool", "confirmed")):
                if len(entry) > 2:
                    del entry[2:]
                    changed = True
            elif len(entry) > 3:
                continue  # already vanished: no more status calls for it
            elif not reliable:
                continue
            elif self.network == "test" and self._bsv_bitails_status(listing, txid) != "not_found":
                continue
            elif len(entry) < 3:
                entry.append(fields.Datetime.to_string(now))
                changed = True
            elif len(entry) < 4 and now >= fields.Datetime.to_datetime(entry[2]) + GONE_GAP:
                entry.append(1)  # vanished: keep the first listing time, stop waiting for it
                changed = True
        if changed:
            self.unfetched_txids = json.dumps(entries, sort_keys=True) if entries else False

    def _bsv_note_unfetched(self, unfetched, txid, listed_at, height):
        """Keep the time of the first listing until the raw transaction can be read."""
        entry = unfetched.get(txid)
        if entry is None:
            unfetched[txid] = [fields.Datetime.to_string(listed_at), height or 0]
        elif height and (not entry[1] or height < entry[1]):
            entry[1] = height

    def _bsv_waiting_unfetched(self):
        """The transactions listed in time that are still not fetched and not vanished.

        A transaction listed in a block below the height at which the address was handed out
        would not be counted, so it is not waited for. Returns the time the last one was first
        listed, or False.
        """
        times = [fields.Datetime.to_datetime(entry[0]) for entry in self._bsv_unfetched().values()
                 if len(entry) < 4 and not self._bsv_before_issue(entry[1])
                 and (self._bsv_in_time(fields.Datetime.to_datetime(entry[0]))
                      or (entry[1] and entry[1] <= self.expiry_height))]
        return max(times, default=False)

    def _bsv_unread(self):
        """The listed transactions no data service could deliver: `{txid: time of the first listing}`.

        One that vanished, or that is older than the address, never counts.
        """
        return {
            txid: fields.Datetime.to_datetime(entry[0])
            for txid, entry in self._bsv_unfetched().items()
            if len(entry) < 4 and not self._bsv_before_issue(entry[1])}

    def _bsv_uncounted(self):
        """The listed transactions that are not counted: `{txid: time of the first listing}`."""
        found = self._bsv_unread()
        for out in self.output_ids:
            if not (out.counted or out.gone or out.before_issue):
                found[out.txid] = out.first_listed_at
        return found

    # -- finality -----------------------------------------------------------------

    def _bsv_recheck_final(self, chain, listing):
        for out in self.output_ids.filtered(lambda o: not o.final and not o.counted):
            if self._bsv_height(listing, out.txid) is not None:
                out.final = True
                continue
            try:
                raw = self.env["payment.bsv.service"].sudo()._raw_tx(self.network, out.txid)
                tx = core_tx.parse_hex(raw) if raw else None
            except CoreError:
                continue
            if tx and self._bsv_is_final(tx, chain):
                out.final = True

    def _bsv_is_final(self, tx, chain):
        """Whether the next block can include the transaction.

        A wallet can write the height of the newest block into it. That block counts as soon as its
        header is checked, before a second service names it.
        """
        height = max(chain.agreed_height, chain._tip_row().height or 0)
        return is_final(tx, height + 1, chain.agreed_mtp)

    # -- proofs -------------------------------------------------------------------

    def _bsv_prove(self, chain, listing):
        if chain.floor_tripped:
            return
        stored_top = chain._tip_row().height if chain._tip_row() else 0
        for txid in dict.fromkeys(self.output_ids.mapped("txid")):
            outs = self.output_ids.filtered(lambda o: o.txid == txid)
            height = self._bsv_height(listing, txid)
            if height is None or height > stored_top:
                continue
            # An output that is never counted needs no proof.
            if all(out.block_hash or out.before_issue for out in outs):
                continue
            proof = chain._prove(txid)
            if not proof:
                continue
            for out in outs:
                values = {"block_hash": proof["block_hash"], "block_height": proof["block_height"]}
                if proof["coinbase_position"]:
                    values["coinbase"] = True
                if not out.counted and not self._bsv_in_time(out.first_listed_at):
                    # A late output is on time only when its proven block is at or below the
                    # expiry height, not on the word of one data service.
                    values["on_time"] = bool(
                        out.first_mined and proof["block_height"] <= self.expiry_height)
                new_before_issue = (not out.before_issue and not out.counted_at_settlement
                                    and self._bsv_before_issue(proof["block_height"]))
                if new_before_issue:
                    # The proven block is below the height at which the address was handed out.
                    values.update({"before_issue": True, "counted": False})
                out.write(values)
                if new_before_issue:
                    _logger.warning(BEFORE_ISSUE_LOG, out.txid, out.vout, self.address)
                if out.final is False:
                    out.final = True

    # -- counting -----------------------------------------------------------------

    def _bsv_count(self, chain, listing, now):
        """An output counts when two families agree."""
        network = self.network
        aware = set(MEMPOOL_AWARE[network])
        for out in self.output_ids.filtered(
                lambda o: not o.counted and o.raw_ok and o.final and not o.gone
                and not o.before_issue):
            txid = out.txid
            if out.first_mined and not out.block_hash and not self._bsv_in_time(out.first_listed_at):
                continue
            families = self._bsv_all_families(listing, out)
            if network == "test" and "bsva" in families and "bitails" not in families:
                self._bsv_bitails_status(listing, txid)
                families = self._bsv_all_families(listing, out)
            if len(families & aware) >= 2:
                out.counted = True
                continue
            if out.block_hash:
                if network == "main" and len(families) < 2:
                    self._bsv_bitails_confirmed(listing)
                    families = self._bsv_all_families(listing, out)
                if len(families) >= 2:
                    out.counted = True

    # -- double-spend check -------------------------------------------------------

    def _bsv_double_spend(self, chain):
        if self.network != "main" or self.status == "settled" or not self.watching:
            return
        groups = {}
        for out in self.output_ids:
            if out.counted and out.double_spend_state == "pending" and not out.block_hash:
                groups.setdefault(out.txid, out.browse())
                groups[out.txid] |= out
        now = fields.Datetime.now()
        # The time of the last answer is kept on the output, so every process keeps the pace.
        due = now - timedelta(seconds=DOUBLE_SPEND_RECHECK_SECONDS)
        conflicts = {}
        for out in self.output_ids:
            if out.counted and out.double_spend_state == "conflict" and not out.block_hash and not out.gone:
                conflicts.setdefault(out.txid, out.browse())
                conflicts[out.txid] |= out
        for outs in groups.values():
            self._bsv_double_spend_txid(outs)
            if outs[0].double_spend_state == "conflict":
                outs.double_spend_asked_at = now
        for outs in conflicts.values():
            if not outs[0].double_spend_asked_at or outs[0].double_spend_asked_at <= due:
                outs.double_spend_asked_at = now
                self._bsv_double_spend_txid(outs, recheck=True)

    def _bsv_arc_services(self):
        services = self.env["payment.bsv.service"].sudo().search([
            ("kind", "=", "broadcaster"), ("network", "=", "main"), ("active", "=", True)])
        return {service.code: service for service in services}

    def _bsv_arc_call(self, service, method, ef_hex=None, txid=None):
        """One Broadcaster request under the call budget.

        Returns `(reply, sent)`. `reply` is None for no answer. `sent` is False only when the call
        budget held the request back, so a request that timed out still counts as sent.
        """
        if method == "POST":
            ok, reply = service._ask(
                lambda s: core_broadcaster.submit_ef(s._transport(), s.base_url, ef_hex), 10)
        else:
            ok, reply = service._ask(
                lambda s: core_broadcaster.get_status(s._transport(), s.base_url, txid), 1)
        if not ok:
            return None, reply != NO_BUDGET
        if reply.status in (429, 503):
            retry = core_broadcaster._retry_after(reply.headers) or core_broadcaster.DEFAULT_RETRY_AFTER
            service._note("Status %s" % reply.status, retry)
        return reply, True

    def _bsv_ef_hex(self, txid):
        """The Extended Format hex of a payer transaction, or None while a parent is missing.

        Raises `TooLarge` when the parents are more than the call budget of the chain data
        services lets one check read (`_raw_tx_parent_limit`). The number of inputs does not matter.
        """
        service_model = self.env["payment.bsv.service"].sudo()
        cache = self.env["payment.bsv.raw.cache"].sudo()
        raw = cache._cached(self.network, [txid]).get(txid)
        if not raw:
            raw = service_model._raw_tx(self.network, txid)
            if raw:
                cache._keep(self.network, txid, raw)
        if not raw:
            return None
        tx = core_tx.parse_hex(raw)
        parent_ids = list(dict.fromkeys(txin.prev_txid for txin in tx.inputs))
        limit = service_model._raw_tx_parent_limit(self.network)
        if limit is not None and len(parent_ids) > limit:
            raise TooLarge("More parent transactions than the call budget allows.", "too many parents")
        # Parents read in an earlier run are kept. If the calls free in this minute do not cover
        # the rest, nothing is read now, so one big transaction does not use up the share that
        # the other invoices need; the output stays pending and the check goes on later.
        known = cache._cached(self.network, parent_ids)
        missing = [parent for parent in parent_ids if parent not in known]
        free = service_model._raw_tx_calls_free(self.network)
        if free is not None and len(missing) > free:
            return None
        parents = []
        for parent in parent_ids:
            parent_raw = known.get(parent)
            if not parent_raw:
                parent_raw = service_model._raw_tx(self.network, parent)
                if not parent_raw:
                    return None
                cache._keep(self.network, parent, parent_raw)
            parents.append({"txid": parent, "raw_hex": parent_raw})
        return core_tx.to_extended_format(tx, parents, max_inputs=None).hex()

    def _bsv_double_spend_txid(self, outs, recheck=False):
        """Ask the Broadcaster about one transaction.

        With `recheck` the transaction was refused before. The new answer replaces the state, so
        the accepted payments are worked out again on every pass. A refusal, no answer or a
        request held back leaves it as it was, and the module's own submit cap does not apply.
        So does a reply that carries no transaction status: a 404, a 429, a 503, a 5xx or a refusal
        that is not a conflict.
        """
        first = outs[0]
        services = self._bsv_arc_services()
        codes = [c for c in BROADCASTER_ORDER if c in services]
        stored_submits = first.double_spend_submits
        submits = 0 if recheck else stored_submits
        state, instance, detail = (
            "conflict" if recheck else "pending", first.double_spend_instance, first.double_spend_detail or "")
        answered = False
        try:
            verdict = None
            if instance and instance in services:
                reply, _sent = self._bsv_arc_call(services[instance], "GET", txid=first.txid)
                if reply is None:
                    return
                verdict = core_broadcaster.verdict(reply, submits)
                answered = reply.status == 200
                if verdict.double_spend_state == "pending" and verdict.resubmit:
                    again, took, submits = self._bsv_double_spend_post(
                        first.txid, [instance], services, submits)
                    if again is not None:
                        verdict, instance = again, took
                        answered = bool(took)
            elif submits >= DOUBLE_SPEND_MAX_SUBMITS and not recheck:
                state = "unavailable"
            elif codes:
                verdict, instance, submits = self._bsv_double_spend_post(first.txid, codes, services, submits)
                answered = bool(instance)
            else:
                state = "unavailable"
            if verdict is not None and verdict.double_spend_state == "conflict":
                answered = True
            if recheck and not answered:
                return
            if verdict is not None:
                state = verdict.double_spend_state
                if state == "conflict" and verdict.competing_txs:
                    detail = json.dumps(verdict.competing_txs, sort_keys=True)[:500]
                elif recheck and state != "conflict":
                    detail = ""
        except TooLarge:
            if recheck:
                return
            # Any size limit hit while reading the payer transaction or its parents (more parents
            # than the call budget, a transaction above the size cap) makes the output wait for 1
            # confirmation under "Is unconfirmed", so a payer cannot skip the check with a big
            # transaction. Timeouts and outages keep "unavailable".
            state = "too_large"
        outs.write({
            "double_spend_state": state, "double_spend_instance": instance or False,
            "double_spend_submits": stored_submits if recheck else submits,
            "double_spend_detail": detail or False,
        })

    def _bsv_double_spend_post(self, txid, codes, services, submits):
        """Submit to the first instance that answers. Returns `(verdict, instance, submits)`."""
        ef_hex = self._bsv_ef_hex(txid)
        if ef_hex is None:
            return None, False, submits
        prior_460 = 0
        for code in codes:
            if submits >= DOUBLE_SPEND_MAX_SUBMITS:
                break
            service = services[code]
            reply, sent = self._bsv_arc_call(service, "POST", ef_hex=ef_hex)
            if sent:
                submits += 1
            if reply is None:
                continue
            if reply.status in (429, 503):
                continue
            verdict = core_broadcaster.verdict(reply, submits - 1, prior_460)
            if verdict.reread_policy and submits < DOUBLE_SPEND_MAX_SUBMITS:
                ok, policy = service._ask(
                    lambda s: core_broadcaster.get_policy(s._transport(), s.base_url))
                if ok:
                    service._store_policy(policy)
                prior_460 += 1
                again, sent = self._bsv_arc_call(service, "POST", ef_hex=ef_hex)
                if sent:
                    submits += 1
                if again is None:
                    return None, False, submits
                reply = again
                verdict = core_broadcaster.verdict(again, submits - 1, prior_460)
            if verdict.module_error:
                _logger.error("The Broadcaster refused an Extended Format transaction twice.")
            took = reply.status == 202
            return verdict, (code if took else False), submits
        return None, False, submits

    # -- gone --------------------------------------------------------------------

    def _bsv_all_reliable(self, listing):
        """True when every history service answered in a way that can be relied on."""
        network = self.network
        return set(HISTORY_FAMILIES[network]) <= listing.answered and (
            {"bsva", "bananablocks"} <= listing.reliable if network == "main"
            else "bsva" in listing.reliable)

    def _bsv_unlisted_is_reliable(self, chain, listing, run_start):
        """True when a txid missing from the listings really is missing (no reorg, reliable answers)."""
        quiet = not chain.last_reorg_at or chain.last_reorg_at < run_start
        return self._bsv_all_reliable(listing) and quiet

    def _bsv_asks_status(self, listing, out, reliable):
        """Whether the gone check asks the Bitails status of `out`: on the test network, for an
        unproven output no family lists, once the listings can be relied on or after it was
        seen missing."""
        return (self.network == "test" and not listing.seen.get(out.txid) and not out.block_hash
                and bool(reliable or out.gone or out.gone_seen_at))

    def _bsv_status_of_unlisted(self, chain, listing, run_start):
        """Ask the Bitails status the gone check needs before the proof step, so that a block
        height in the answer is proven in this check."""
        if self.network != "test":
            return
        reliable = self._bsv_unlisted_is_reliable(chain, listing, run_start)
        for out in self.output_ids:
            if self._bsv_asks_status(listing, out, reliable):
                self._bsv_bitails_status(listing, out.txid)

    def _bsv_gone(self, chain, listing, now, run_start, notes):
        network = self.network
        reliable = self._bsv_unlisted_is_reliable(chain, listing, run_start)
        for out in self.output_ids:
            status = None
            if self._bsv_asks_status(listing, out, reliable):
                status = self._bsv_bitails_status(listing, out.txid)
            if listing.seen.get(out.txid) or out.block_hash or status in ("mempool", "confirmed"):
                if out.gone or out.gone_seen_at:
                    out.write({"gone": False, "gone_seen_at": False})
                continue
            if not reliable:
                continue
            if network == "test" and status != "not_found":
                continue
            if not out.gone_seen_at:
                out.gone_seen_at = now
            elif not out.gone and now >= out.gone_seen_at + GONE_GAP:
                out.gone = True

    # -- confirmations --------------------------------------------------------------------

    def _bsv_confirmations(self, chain):
        lowest = chain._headers().search(
            [("network", "=", chain.network)], order="height asc", limit=1).height
        stored = set(chain._headers().search([
            ("network", "=", chain.network), ("block_hash", "in", self.output_ids.mapped("block_hash"))
        ]).mapped("block_hash"))
        for out in self.output_ids:
            if chain.floor_tripped or not out.block_hash:
                count = 0
            elif out.block_hash not in stored and out.block_height >= lowest:
                count = 0
            elif out.block_height <= chain.agreed_height:
                count = chain.agreed_height - out.block_height + 1
            else:
                count = 0
            if out.confirmations != count:
                out.confirmations = count

    # -- point of sale order closed ------------------------------------------------

    def _bsv_pos_closed(self):
        """Whether the point of sale order is posted or invoiced, so that Odoo refuses the payment.

        Other orders and invoices take a settled payment: only draft or sent quotations are
        confirmed, a cancelled order stays cancelled, and the money is booked.
        """
        tx = self.transaction_id
        if tx.state == "done":
            return self.pos_closed
        return tx._bsv_pos_order_closed()

    # -- what the clock may end ---------------------------------------------------

    def _bsv_first_answer_after_the_end(self, listing):
        """Keep the time of the first reliable answer that was asked for after monitoring.

        The extra week counts from it and not from the clock: after a long stop of the scheduled
        check, one call that fails in the first check decides nothing.
        """
        if (not self.overtime_from and listing.reliable_at
                and listing.reliable_at >= self.monitoring_ends_at):
            self.overtime_from = listing.reliable_at

    def _bsv_week_over(self, now):
        """Whether the extra week after monitoring is over."""
        return bool(self.overtime_from and now >= self.overtime_from + WATCH_EXTRA)

    def _bsv_blocks_known(self, chain, listing, now):
        """Whether this check knows the block of every payment after the end of monitoring.

        A data service answered, two services agree on the newest block, and no block it named still
        waits for its proof. A week later the answer is enough.
        """
        end = lifecycle.monitored_until(
            self.expires_at, self.monitoring_ends_at,
            self._bsv_full_at(self.output_ids.filtered(lambda o: o.counted and not lifecycle._dropped(o))))
        if not listing.reliable_at or listing.reliable_at < end:
            return False
        if self._bsv_week_over(now):
            return True
        return bool(
            chain.last_ok_at and chain.last_ok_at >= end and not chain.floor_tripped
            and chain.agreed_height >= (chain._tip_row().height or 0)
            and not self.output_ids.filtered(
                lambda o: o.counted and not o.block_hash and self._bsv_height(listing, o.txid)))

    def _bsv_watch_complete(self, listing, now):
        """Whether nothing can be missing any more after the end of monitoring.

        Every service answered a question asked after it, and every listed transaction is counted.
        A week later one answer is enough.
        """
        if not listing.reliable_at or listing.reliable_at < self.monitoring_ends_at:
            return False
        if self._bsv_week_over(now):
            return True
        return bool(self._bsv_all_reliable(listing) and not listing.more_pages
                    and not self._bsv_uncounted())

    # -- evaluate and write ------------------------------------------------------

    def _bsv_snapshot(self, chain, listing, now, pos_closed):
        outputs = []
        # An output that is never counted plays no part in the status.
        for out in self.output_ids.filtered(lambda o: not o.before_issue):
            outputs.append(lifecycle.OutputSnapshot(
                out.txid, out.vout, int(out.sats), out.first_listed_at, bool(out.on_time),
                self._bsv_all_families(listing, out), bool(out.raw_ok), bool(out.final),
                bool(out.coinbase),
                out.double_spend_state or "pending", out.confirmations, bool(out.counted),
                bool(out.counted_at_settlement), bool(out.gone)))
        unfetched_at = self._bsv_waiting_unfetched()
        return lifecycle.InvoiceSnapshot(
            self.status, self.exception, self.held, self.odoo_target,
            self.accepted_at or None, self.settled_at or None, self.expires_at,
            self.monitoring_ends_at, int(self.expected_sats), int(self.threshold_sats),
            self.speed_policy or "1", bool(pos_closed), not self.is_live, outputs,
            bool(unfetched_at), bool(self.late_from),
            self._bsv_blocks_known(chain, listing, now), self._bsv_watch_complete(listing, now),
            unfetched_at or None)

    def _bsv_finish(self, chain, listing, now, pos_closed, reasons, notes):
        self.ensure_one()
        result = lifecycle.evaluate(self._bsv_snapshot(chain, listing, now, pos_closed), now)
        counted = self.output_ids.filtered(
            lambda o: o.counted and not o.gone
            and not (o.double_spend_state == "conflict" and o.confirmations < 1))
        received = int(sum(counted.mapped("sats")))
        # Only settled money can be refunded: the outputs that meet the settle condition.
        unsettled = counted.filtered(lambda o: not lifecycle._settle_condition(o, self.speed_policy or "1"))
        settled = received - int(sum(unsettled.mapped("sats")))
        values = {
            "status": result.status, "exception": result.exception, "held": result.held,
            "received_sats": received, "settled_sats": settled,
            # The confirmations of every payment are updated on each block: money that is counted
            # and not yet settled keeps being checked, whatever the status, until it settles or drops.
            "watching": bool(result.watching or unsettled),
            "next_check_at": result.next_check_at, "last_check_at": now,
            "delayed": bool(result.delayed or reasons),
            "delayed_reason": "; ".join(reasons) if reasons else False,
            "pos_closed": bool(pos_closed),
        }
        full_at = self._bsv_full_at(counted)
        if full_at and not self.full_at:
            values["full_at"] = full_at
        if now < self.expires_at:
            values["expiry_height"] = chain.agreed_height
        if result.status == "settled" and self.status != "settled":
            values["settled_at"] = now
        if result.settled_outputs:
            names = set(result.settled_outputs)
            self.output_ids.filtered(
                lambda o: lifecycle.output_name(o) in names).counted_at_settlement = True
        target = result.odoo_target
        if self._bsv_returned(result.status, result.held, received):
            # Done refunds returned all of it while an output that was counted later is gone.
            values["held"], target = "none", "cancel"
        # A payment that is Processing again after a stay in New is queued once more, so that
        # the reference of the transaction follows the transaction that completed it.
        target_changed = target != self.odoo_target or (
            result.status == "processing" and self.status != "processing")
        if target_changed:
            values["odoo_target"] = target
            values["odoo_target_seq"] = self.odoo_target_seq + 1
        old_message, old_status = self._bsv_state_message(), (self.status, self.exception)
        self.write(values)
        if self.status in CLOSED and (self.status, self.exception) != old_status:
            self._bsv_mark_noted()
        if target_changed:
            self._bsv_record(values["odoo_target_seq"])
        elif target in ("pending", "cancel") and (
                self._bsv_state_message() not in (False, old_message)):
            # The target stays the same, but the message the transaction shows changed (a late
            # payment after Expired, a held payment after Processing): queue it once more.
            self.write({"odoo_target_seq": self.odoo_target_seq + 1})
            self._bsv_record(self.odoo_target_seq)
        elif 0 < self._bsv_processing_errors() < PROCESSING_TRIES:
            # Odoo stopped with an error on this payment and does not try it again by itself.
            self.write({"odoo_target_seq": self.odoo_target_seq + 1})
            self._bsv_record(self.odoo_target_seq)
        try:
            with self.env.cr.savepoint():
                self._bsv_notify(notes)
        except Exception:  # noqa: BLE001 - a failed note must not undo the check
            _logger.exception("Writing the note for payment %s failed.", self.reference)
            if not self._bsv_week_over(now):
                self.watching = True  # The next check writes the note.
        if self._bsv_recording():
            self.watching = True  # The next check gives it to Odoo again or writes the note.

    def _bsv_processing_errors(self):
        """How often Odoo failed to bring its transaction to the state of this payment.

        0 when it did, or when the last try is still in the queue.
        """
        self.ensure_one()
        tx = self.transaction_id
        if tx.state == "done":
            return 0
        rows = self.env["payment.data"].sudo().search([("transaction_id", "=", tx.id)])
        failed = [
            row.payload.get("bsv_seq") for row in rows
            if row.errored and row.payload.get("bsv_target", self.odoo_target) == self.odoo_target]
        # A try that worked leaves no row.
        return len(failed) if self.odoo_target_seq in failed else 0

    def _bsv_recording(self):
        """Whether Odoo still has to record this settled payment, and no note tells that it could
        not."""
        self.ensure_one()
        if (self.status != "settled" or self.odoo_target != "done"
                or "unregistered" in self._bsv_told()):
            return False
        tx = self.transaction_id
        if tx.state == "done":
            return not tx.is_post_processed
        return bool(self.env["payment.data"].sudo().search_count(
            [("transaction_id", "=", tx.id)], limit=1))

    def _bsv_not_registered(self):
        """Whether Odoo gave up on a settled payment.

        Its processing failed every time, the point of sale order was posted before Odoo added the
        payment to it, or Odoo tried for a day to record it on the order or invoice.
        """
        self.ensure_one()
        if self.status != "settled" or self.odoo_target != "done":
            return False
        tx = self.transaction_id
        if tx.state == "done":
            return not tx.is_post_processed and (
                tx._bsv_pos_order_closed()
                or tx.last_state_change < self.last_check_at - POST_PROCESSING_TIME)
        return self._bsv_processing_errors() >= PROCESSING_TRIES

    def _bsv_completing_txid(self):
        """The transaction that brought the counted total to the threshold, or False."""
        self.ensure_one()
        counted = self.output_ids.filtered(
            lambda o: o.counted and not o.gone
            and not (o.double_spend_state == "conflict" and o.confirmations < 1))
        running = 0
        for out in sorted(counted, key=lambda o: (o.first_listed_at, o.txid, o.vout)):
            running += out.sats
            if running >= self.threshold_sats:
                return out.txid
        return False

    @staticmethod
    def _bsv_full_at(counted):
        """Arrival time of the output with which the counted total first reaches the threshold."""
        threshold = counted[:1].invoice_id.threshold_sats if counted else 0
        running = 0
        ordered = sorted(counted, key=lambda o: (o.first_listed_at, o.txid, o.vout))
        for out in ordered:
            running += out.sats
            if running >= threshold:
                return out.first_listed_at
        return None
