import json
import logging
import time
from datetime import timedelta
from urllib.parse import urlsplit

import psycopg2.errors

from odoo import api, fields, models

from ..bsv_core import services as core_services
from ..bsv_core import tx as core_tx
from ..bsv_core.errors import CoreError, ServiceError, TooLarge
from .bsv_transport import requests_transport

_logger = logging.getLogger(__name__)

# Chain data families asked for address history, per network.
HISTORY_FAMILIES = {"main": ("bsva", "bananablocks"), "test": ("bsva", "bitails")}
# The address check at checkout asks one family after another.
ADDRESS_CHECK_ORDER = {"main": ("bsva", "bananablocks", "bitails"), "test": ("bsva", "bitails")}
# Source order for a raw transaction and for a Merkle proof.
RAW_TX_ORDER = {"main": ("bsva", "bananablocks", "bitails"), "test": ("bsva", "bitails")}
PROOF_ORDER = {"main": ("bananablocks", "bitails", "bsva"), "test": ("bitails", "bsva")}
CLAIM_TRIES = 3
# How long after the start of the next second a call that found a full second tries once more.
SECOND_MARGIN = 0.005
NO_BUDGET = "The call budget is used up or the service is paused."
# Whether a window has run out and starts again with the next call.
RESETS = {
    "win_reset": "(window_start IS NULL OR window_start < (now() AT TIME ZONE 'UTC') - interval '1 minute')",
    "hour_reset": "(hour_start IS NULL OR hour_start < (now() AT TIME ZONE 'UTC') - interval '1 hour')",
    "day_reset": "(day_start IS NULL OR day_start < (now() AT TIME ZONE 'UTC') - interval '1 day')",
}
# The service is not paused and every window has room for the call. A limit of 0 means none.
ROOM = """(blocked_until IS NULL OR blocked_until < (now() AT TIME ZONE 'UTC'))
              AND (%(per_min)s = 0 OR {win_reset} OR COALESCE(used_in_window, 0) + %(cost)s <= %(per_min)s)
              AND (%(per_hour)s = 0 OR {hour_reset} OR COALESCE(used_in_hour, 0) + %(cost)s <= %(per_hour)s)
              AND (%(per_day)s = 0 OR {day_reset} OR COALESCE(used_today, 0) + %(cost)s <= %(per_day)s)"""


class PaymentBsvService(models.Model):
    _name = "payment.bsv.service"
    _description = "Bitcoin SV outside service"
    _order = "kind, network, code"

    _code_unique = models.Constraint("UNIQUE(code)", "Code must be unique.")

    code = fields.Char(required=True)
    name = fields.Char(required=True)
    family = fields.Selection(
        [
            ("bsva", "WhatsOnChain / BSV Association"),
            ("bananablocks", "BananaBlocks"),
            ("bitails", "Bitails"),
            ("gorillapool", "GorillaPool"),
            ("none", "None"),
        ],
        required=True,
    )
    kind = fields.Selection(
        [("read", "Chain data"), ("broadcaster", "Broadcaster"), ("rate", "Price source")],
        required=True,
    )
    network = fields.Selection([("main", "Main"), ("test", "Test")], required=True)
    base_url = fields.Char(required=True)
    active = fields.Boolean(default=True)
    budget_per_sec = fields.Integer(string="Calls per second")
    budget_per_min = fields.Integer(string="Calls per minute")
    budget_per_day = fields.Integer(string="Calls per day")
    second_start = fields.Datetime()
    used_in_second = fields.Integer()
    window_start = fields.Datetime()
    used_in_window = fields.Integer()
    hour_start = fields.Datetime()
    used_in_hour = fields.Integer()
    day_start = fields.Datetime()
    used_today = fields.Integer()
    blocked_until = fields.Datetime()
    policy_json = fields.Text()
    policy_read_at = fields.Datetime()
    last_ok_at = fields.Datetime()
    last_error = fields.Char(size=200)

    # === OUTSIDE CALLS === #

    @api.model
    def _transport(self):
        """The function the core uses to send requests. Tests replace it."""
        return requests_transport

    def _claim(self, cost=1, full_budget=False):
        """Take `cost` units of this service's call budget.

        Runs on separate cursors and commits at once. Returns False when the service is
        blocked or its budget is used up. 30 % of each budget stays free for new customers
        unless `full_budget` is set. The share of a per-day budget is paced by the hour so that
        it lasts the whole day: without `full_budget` at most a 24th of it is taken in one hour,
        and it has no day count of its own. Only the calls of the share count in that hour, so
        the calls with the whole budget, such as those of the chain step, never take the hour of
        the payment checks. Every call counts in the day, which is held to the whole per-day
        budget for every call: calls with the whole budget can therefore still leave the checks
        short at the end of a day. The per-minute, per-hour and per-day room is looked at first,
        without taking anything, so a budget that is used up never takes or waits for a
        per-second slot.
        """
        self.ensure_one()
        # 70 % in whole numbers, so that 180 gives 126 and not 125.
        per_min = self.budget_per_min if full_budget else self.budget_per_min * 7 // 10
        share_day = 0 if full_budget else self.budget_per_day * 7 // 10
        # A budget of 0 means no limit. A share that rounds down to 0 means no call.
        if (self.budget_per_min and not per_min) or (
                self.budget_per_day and not full_budget and not share_day):
            return False
        per_hour = max(1, share_day // 24) if share_day else 0
        params = {"id": self.id, "cost": cost, "per_min": per_min, "per_hour": per_hour,
                  "per_day": self.budget_per_day, "hour_cost": 0 if full_budget else cost}
        if self.budget_per_sec:
            if not self._has_room(params):
                return False
            if not self._claim_second(cost):
                return False
        query = """
            UPDATE payment_bsv_service SET
                window_start = CASE WHEN {win_reset} THEN (now() AT TIME ZONE 'UTC')
                                    ELSE window_start END,
                used_in_window = CASE WHEN {win_reset} THEN %(cost)s
                                      ELSE used_in_window + %(cost)s END,
                hour_start = CASE WHEN {hour_reset} THEN (now() AT TIME ZONE 'UTC')
                                  ELSE hour_start END,
                used_in_hour = CASE WHEN {hour_reset} THEN %(hour_cost)s
                                    ELSE COALESCE(used_in_hour, 0) + %(hour_cost)s END,
                day_start = CASE WHEN {day_reset} THEN (now() AT TIME ZONE 'UTC')
                                 ELSE day_start END,
                used_today = CASE WHEN {day_reset} THEN %(cost)s
                                  ELSE COALESCE(used_today, 0) + %(cost)s END
            WHERE id = %(id)s AND {room}
            RETURNING id
        """.format(room=ROOM.format(**RESETS), **RESETS)
        for attempt in range(CLAIM_TRIES):
            try:
                with self.env.registry.cursor() as cr:
                    cr.execute(query, params)
                    claimed = bool(cr.fetchone())
                break
            except psycopg2.errors.SerializationFailure:
                time.sleep(0.05 * (attempt + 1))
        else:
            return False
        self.env.invalidate_all()
        return claimed

    def _has_room(self, params):
        """Whether the service is not paused and its minute, hour and day windows have room for
        the claim in `params`. Takes nothing. Read on a new cursor, which sees the last claims."""
        with self.env.registry.cursor() as cr:
            cr.execute(
                "SELECT id FROM payment_bsv_service WHERE id = %(id)s AND {room}".format(
                    room=ROOM.format(**RESETS)), params)
            return bool(cr.fetchone())

    def _second_row(self):
        """The service row that keeps the per-second window of this service's host.

        A limit without a key counts every call to the host, whatever the network in the
        address, so the services of one host share one window: the one on the first row.
        """
        host = urlsplit(self.base_url or "").netloc.lower()
        rows = self.sudo().with_context(active_test=False).search(
            [("budget_per_sec", ">", 0)], order="id")
        return next(
            (row for row in rows if urlsplit(row.base_url or "").netloc.lower() == host), self)

    def _claim_second(self, cost):
        """Take `cost` calls of the per-second budget, waiting for the next second when it is full.

        A per-second limit is waited out, not a reason to skip the call: the call sleeps until
        the next second starts and tries once more. When the next second is full too, the call is
        skipped, and the next service or the next run of the scheduled check makes it. Returns
        False when the service is blocked or no second has room in time.
        """
        query = """
            UPDATE payment_bsv_service SET
                second_start = date_trunc('second', clock_timestamp() AT TIME ZONE 'UTC'),
                used_in_second = CASE WHEN {reset} THEN %(cost)s
                                      ELSE used_in_second + %(cost)s END
            WHERE id = %(id)s
              AND ({reset} OR COALESCE(used_in_second, 0) + %(cost)s <= %(per_sec)s)
            RETURNING id
        """.format(
            # The wall clock, not the start of the transaction: a second is short.
            reset="(second_start IS NULL OR second_start < date_trunc('second', clock_timestamp() AT TIME ZONE 'UTC'))",
        )
        params = {"id": self._second_row().id, "cost": cost, "per_sec": self.budget_per_sec}
        waited = False
        conflicts = 0
        while True:
            try:
                with self.env.registry.cursor() as cr:
                    cr.execute(query, params)
                    if cr.fetchone():
                        return True
                    # Whether the service is paused, and the time left in this second.
                    cr.execute(
                        "SELECT blocked_until IS NOT NULL AND blocked_until >= (now() AT TIME ZONE 'UTC'), "
                        "1 - (EXTRACT(MICROSECONDS FROM clock_timestamp())::bigint %% 1000000) / 1000000.0 "
                        "FROM payment_bsv_service WHERE id = %s", (self.id,))
                    blocked, left = cr.fetchone()
            except psycopg2.errors.SerializationFailure:
                # Another call took a slot at the same moment: look again.
                conflicts += 1
                if conflicts >= CLAIM_TRIES:
                    return False
                time.sleep(0.05 * conflicts)
                continue
            if blocked or waited:
                return False
            waited = True
            time.sleep(float(left) + SECOND_MARGIN)

    def _note(self, error=None, block_seconds=None):
        """Record a failed call (and stop calling for a while) on a separate cursor.

        The service rows are only changed on separate cursors, so a later write on the
        caller's cursor never meets a row that another cursor has just committed.
        """
        self.ensure_one()
        until = None
        if block_seconds:
            until = fields.Datetime.now() + timedelta(seconds=int(block_seconds))
        self._write_status(
            "UPDATE payment_bsv_service SET last_error = %s, "
            "blocked_until = COALESCE(%s, blocked_until) WHERE id = %s",
            ((error or "")[:200] or None, until, self.id))

    def _write_status(self, query, params):
        """Run one status `UPDATE` on a separate cursor.

        A claim that committed on the row meanwhile makes the update fail with a serialization
        failure. It is tried again; after the last try the write is skipped, because the next
        call writes the status again. A status write never changes what a call returns.
        """
        for attempt in range(CLAIM_TRIES):
            try:
                with self.env.registry.cursor() as cr:
                    cr.execute(query, params)
                break
            except psycopg2.errors.SerializationFailure:
                time.sleep(0.05 * (attempt + 1))
        else:
            _logger.info("The status of service %s is busy and is written by the next call.", self.code)
        self.env.invalidate_all()

    def _read_client(self):
        """The core client of this read or price service."""
        self.ensure_one()
        if self.code == "coingecko":
            client_class = core_services.CoinGecko
        else:
            client_class = {
                "bsva": core_services.WhatsOnChain,
                "bananablocks": core_services.BananaBlocks,
                "bitails": core_services.Bitails,
            }[self.family]
        return client_class(self._transport(), self.base_url)

    def _ok(self):
        """Record a good answer. Written at most every 30 seconds, on a separate cursor."""
        self.ensure_one()
        self._write_status(
            "UPDATE payment_bsv_service SET last_ok_at = (now() AT TIME ZONE 'UTC'), "
            "last_error = NULL WHERE id = %s AND (last_error IS NOT NULL OR last_ok_at IS NULL "
            "OR last_ok_at < (now() AT TIME ZONE 'UTC') - interval '30 seconds')",
            (self.id,))

    def _store_policy(self, policy):
        """Keep a broadcaster's policy text (separate cursor, like every service write)."""
        self.ensure_one()
        self._write_status(
            "UPDATE payment_bsv_service SET policy_json = %s, "
            "policy_read_at = (now() AT TIME ZONE 'UTC') WHERE id = %s",
            (json.dumps(policy, sort_keys=True), self.id))

    @api.model
    def _service_for(self, network, family, kind="read"):
        return self.sudo().search([
            ("kind", "=", kind), ("family", "=", family),
            ("network", "=", network), ("active", "=", True)], limit=1)

    @api.model
    def _raw_tx_parent_limit(self, network):
        """Most parent transactions one double-spend check can read, or None for no limit.

        Reading a parent costs one call. The limit is what the per-minute budgets of the services
        that give raw transactions allow in one minute, with the same 70 % share `_claim` uses.
        A service with only a per-day budget is not counted; a service without any budget means
        there is no limit.
        """
        total = 0
        for family in RAW_TX_ORDER[network]:
            service = self._service_for(network, family)
            if not service:
                continue
            if not service.budget_per_min:
                if not service.budget_per_day:
                    return None
                continue
            total += service.budget_per_min * 7 // 10
        return max(total - 1, 0)

    @api.model
    def _raw_tx_calls_free(self, network):
        """Calls of the 70 % share still free now for reading raw transactions, or None.

        The same share and the same reset rules as `_claim`: a window older than one minute
        counts as unused. A service with only a per-day budget is not counted; a service without
        any budget means there is no limit (None). A service that is paused gives no calls.
        """
        now = fields.Datetime.now()
        total = 0
        for family in RAW_TX_ORDER[network]:
            service = self._service_for(network, family)
            if not service:
                continue
            if not service.budget_per_min:
                if not service.budget_per_day:
                    return None
                continue
            if service.blocked_until and service.blocked_until >= now:
                continue
            share = service.budget_per_min * 7 // 10
            if service.window_start and service.window_start >= now - timedelta(minutes=1):
                share -= service.used_in_window or 0
            total += max(share, 0)
        return total

    def _ask(self, call, cost=1, full_budget=False):
        """Make one outside call under the call budget.

        `call(service)` does the request through the core client. Returns `(True, value)` or
        `(False, reason text)`. A 429 or 503 pauses the service for the time the answer says
        (else 60 seconds). An answer above the size cap raises `TooLarge` after it is noted.
        """
        self.ensure_one()
        if not self._claim(cost, full_budget):
            return False, NO_BUDGET
        try:
            value = call(self)
        except TooLarge as exc:
            self._note(str(exc.reason))
            raise
        except ServiceError as exc:
            blocked = (exc.retry_after or 60) if exc.status in (429, 503) else None
            text = "Status %s" % exc.status if exc.status else "No answer"
            self._note(text, blocked)
            return False, text
        except CoreError as exc:
            self._note(str(exc.reason))
            return False, str(exc.reason)
        self._ok()
        return True, value

    # === READS FOR THE CHAIN === #

    @api.model
    def _tip(self, network, family, full_budget=False):
        """The tip a family reports: `{"height", "hash"}`, or None when it does not answer."""
        service = self._service_for(network, family)
        if not service:
            return None
        if family == "bitails":
            ok, value = service._ask(lambda s: s._read_client().tip(), 1, full_budget)
        else:
            ok, value = service._ask(lambda s: s._read_client().chain_info(), 1, full_budget)
        if not ok:
            return None
        return {"height": value["height"], "hash": value["hash"]}

    @api.model
    def _raw_tx(self, network, txid):
        """Raw transaction hex from the first family that gives one that hashes to `txid`.

        Raises `TooLarge` when a family reports a transaction above 1,000,000 bytes.
        """
        for family in RAW_TX_ORDER[network]:
            service = self._service_for(network, family)
            if not service:
                continue
            ok, text = service._ask(lambda s: s._read_client().raw_tx(txid))
            if not ok:
                continue
            raw = bytes.fromhex(text)
            if len(raw) > core_tx.MAX_RAW_BYTES:
                raise TooLarge("The raw transaction is larger than 1,000,000 bytes.", "too large")
            if core_tx.txid(raw) == txid.lower():
                return text
        return None

    @api.model
    def _proof_answers(self, network, txid):
        """Yield `(family, proof)` for each family in the proof order that has a proof."""
        for family in PROOF_ORDER[network]:
            service = self._service_for(network, family)
            if not service:
                continue
            ok, proof = service._ask(lambda s: s._read_client().tsc_proof(txid))
            if ok and proof is not None:
                yield family, proof

    @api.model
    def _history(self, network, addresses, full_budget=False):
        """Ask both chain data families for the history of up to 20 addresses.

        Returns `{family: {address: entry} or None}`. An entry has `answered`, `confirmed`,
        `unconfirmed` and `unconfirmed_reliable` as in `bsv_core.services`. A family maps to
        None when it did not answer at all (no budget, error, bad answer).
        """
        return {
            family: self._history_family(network, family, addresses, full_budget)
            for family in HISTORY_FAMILIES[network]
        }

    @api.model
    def _history_family(self, network, family, addresses, full_budget=False):
        """The history of up to 20 addresses from one family, as in `_history`, or None."""
        service = self.sudo().search([
            ("kind", "=", "read"), ("family", "=", family),
            ("network", "=", network), ("active", "=", True)], limit=1)
        return service._history_one(addresses, full_budget) if service else None

    def _history_one(self, addresses, full_budget):
        """The history of up to 20 addresses from this service, or None when it gave none.

        Bitails is asked one address after another. When a call is refused by the budget or
        fails, the answers read before it are kept and the other addresses have no answer.
        """
        self.ensure_one()
        answers = {}
        try:
            client = self._read_client()
            if self.family == "bitails":
                for address in addresses:
                    if not self._claim(1, full_budget):
                        break
                    reply = client.address_history(address)
                    answers[address] = {
                        "answered": True, "confirmed": reply["confirmed"], "unconfirmed": [],
                        "confirmed_error": "", "unconfirmed_error": "",
                        "unconfirmed_reliable": False, "next_page": bool(reply["pgkey"]),
                    }
                if answers:
                    self._ok()
                return answers or None
            if not self._claim(1, full_budget):
                return None
            answers = client.address_history(list(addresses))
            self._ok()
            return answers
        except ServiceError as exc:
            self._note("Status %s" % exc.status,
                       (exc.retry_after or 60) if exc.status in (429, 503) else None)
            return answers or None
        except CoreError as exc:
            self._note(str(exc.reason))
            return answers or None

    def _address_used(self, addresses):
        """Whether this service lists a transaction for each of up to 20 addresses.

        For the address check at checkout. Returns `{address: bool}` for the addresses its
        answer decides, empty when it did not answer. Any listed transaction, confirmed or
        not, means used. Bitails is asked one address after another, and the reading stops at
        the first address with no history, at the first answer that is not understood, or at a
        failed call (the answers read before it are kept). These calls use the full read budget.
        """
        self.ensure_one()
        answers = {}
        called = False
        try:
            client = self._read_client()
            if self.family == "bitails":
                for address in addresses:
                    if not self._claim(1, True):
                        break
                    called = True
                    used = client.address_used(address)
                    if used is None:
                        break
                    answers[address] = used
                    if not used:
                        break
            elif self._claim(1, True):
                called = True
                answers = client.address_used(list(addresses))
        except ServiceError as exc:
            self._note("Status %s" % exc.status,
                       (exc.retry_after or 60) if exc.status in (429, 503) else None)
            return answers
        except CoreError as exc:
            self._note(str(exc.reason))
            return answers
        if called:
            self._ok()
        return answers
