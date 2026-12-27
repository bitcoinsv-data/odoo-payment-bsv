import logging

from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import AccessError

from .payment_bsv_rate import CREDIT_TEXT, RATE_SOURCES
from .payment_provider import SPEED_POLICIES

_logger = logging.getLogger(__name__)

_SATS_MESSAGE = "Satoshi amounts are whole numbers and never negative."


class PaymentBsvInvoice(models.Model):
    _name = "payment.bsv.invoice"
    _description = "Bitcoin SV payment"
    _inherit = ["mail.thread"]
    _order = "id desc"
    _rec_name = "reference"

    _transaction_unique = models.Constraint("UNIQUE(transaction_id)")
    _address_unique = models.Constraint("UNIQUE(address)")
    _index_unique = models.Constraint("UNIQUE(key_id, derivation_index)")
    _expected_sats_whole = models.Constraint(
        "CHECK (expected_sats >= 0 AND expected_sats = trunc(expected_sats))", _SATS_MESSAGE,
    )
    _threshold_sats_whole = models.Constraint(
        "CHECK (threshold_sats >= 0 AND threshold_sats = trunc(threshold_sats))", _SATS_MESSAGE,
    )
    _received_sats_whole = models.Constraint(
        "CHECK (received_sats >= 0 AND received_sats = trunc(received_sats))", _SATS_MESSAGE,
    )
    _settled_sats_whole = models.Constraint(
        "CHECK (settled_sats >= 0 AND settled_sats = trunc(settled_sats))", _SATS_MESSAGE,
    )
    _next_check_index = models.Index("(next_check_at) WHERE watching")

    transaction_id = fields.Many2one(
        "payment.transaction", string="Transaction", required=True, ondelete="cascade",
        readonly=True,
    )
    reference = fields.Char(related="transaction_id.reference", store=True, index=True)
    provider_id = fields.Many2one(
        related="transaction_id.provider_id", store=True, string="Provider",
    )
    company_id = fields.Many2one(
        related="transaction_id.company_id", store=True, string="Company",
    )
    key_id = fields.Many2one("payment.bsv.key", string="Key", required=True, ondelete="restrict", readonly=True)
    derivation_index = fields.Integer(required=True, readonly=True)
    address = fields.Char(required=True, index=True, readonly=True)
    network = fields.Selection([("main", "Main"), ("test", "Test")], readonly=True)
    is_live = fields.Boolean(string="Live", readonly=True)
    currency_id = fields.Many2one("res.currency", string="Currency", readonly=True)
    fiat_amount = fields.Monetary(string="Total Fiat", currency_field="currency_id", readonly=True)
    rate = fields.Char(string="Rate", readonly=True)
    # The stored rate in the usual money format of the invoice currency, for the form.
    exchange_rate = fields.Monetary(
        string="Exchange Rate", currency_field="currency_id", compute="_compute_exchange_rate")
    rate_source = fields.Selection(RATE_SOURCES, string="Rate source", readonly=True)
    rate_time = fields.Datetime(string="Rate time", readonly=True)
    expected_sats = fields.Float(string="Expected (sats)", digits=(16, 0), readonly=True)
    threshold_sats = fields.Float(string="Threshold (sats)", digits=(16, 0), readonly=True)
    received_sats = fields.Float(string="Received (sats)", digits=(16, 0), default=0, readonly=True)
    # The received satoshis that meet the settle condition: what a refund may return.
    settled_sats = fields.Float(string="Settled (sats)", digits=(16, 0), default=0, readonly=True)
    speed_policy = fields.Selection(SPEED_POLICIES, string="Transaction Speed", readonly=True)
    tolerance = fields.Float(digits=(5, 2), readonly=True)
    invoice_expiration = fields.Integer(
        string="Invoice expires if the full amount has not been paid after … minutes", readonly=True)
    monitoring_expiration = fields.Integer(
        string="Payment invalid if transactions fails to confirm … minutes after invoice expiration",
        readonly=True)
    created_at = fields.Datetime(readonly=True)
    expires_at = fields.Datetime(string="Expiration Date", readonly=True)
    monitoring_ends_at = fields.Datetime(string="Monitoring Date", readonly=True)
    issued_height = fields.Integer(readonly=True)
    expiry_height = fields.Integer(readonly=True)
    late_from = fields.Datetime(
        help="The time of the first answer of a data service after expiry. A payment first listed "
             "after this time is late, unless it was in a block before expiry.",
        readonly=True)
    overtime_from = fields.Datetime(
        help="The time of the first answer of a data service after the monitoring period.",
        readonly=True)
    status = fields.Selection(
        [
            ("new", "New"),
            ("processing", "Processing"),
            ("settled", "Settled"),
            ("expired", "Expired"),
            ("invalid", "Invalid"),
        ],
        default="new",
        tracking=True,
        required=True,
        readonly=True,
    )
    exception = fields.Selection(
        [
            ("none", ""),
            ("paid_partial", "Paid partial"),
            ("paid_over", "Paid over"),
            ("paid_late", "Paid late"),
            ("marked", "Marked"),
        ],
        default="none",
        tracking=True,
        required=True,
        readonly=True,
    )
    full_at = fields.Datetime(readonly=True)
    settled_at = fields.Datetime(string="Payment Date", readonly=True)
    held = fields.Selection(
        [("none", "None"), ("pos_closed", "You cannot edit a payment for a posted order.")],
        string="On Hold",
        default="none",
        required=True,
        readonly=True,
    )
    accepted_by = fields.Many2one("res.users", string="Accepted by", readonly=True)
    accepted_at = fields.Datetime(readonly=True)
    odoo_target = fields.Selection(
        [
            ("draft", "Draft"),
            ("pending", "Pending"),
            ("done", "Done"),
            ("cancel", "Canceled"),
            ("error", "Error"),
        ],
        default="draft",
        required=True,
        readonly=True,
    )
    odoo_target_seq = fields.Integer(default=0, readonly=True)
    watching = fields.Boolean(default=True, index=True, readonly=True)
    next_check_at = fields.Datetime(index=True, default=fields.Datetime.now, readonly=True)
    last_check_at = fields.Datetime(readonly=True)
    delayed = fields.Boolean(default=False, readonly=True)
    delayed_reason = fields.Char(readonly=True)
    pos_closed = fields.Boolean(default=False, readonly=True)
    large_txids = fields.Char(readonly=True)
    other_txids = fields.Text(
        help="Transactions listed for the address that pay nothing to it (spends of its money). "
             "They are not fetched again.",
        readonly=True,
    )
    unfetched_txids = fields.Text(
        help="Transactions that were listed for the address but could not be fetched yet, with "
             "the time and block height of the first listing, as JSON.",
        readonly=True,
    )
    unfetched_families = fields.Text(readonly=True)
    unusual = fields.Boolean(compute="_compute_unusual", store=True, index=True)
    note_key = fields.Char(readonly=True)
    noted_txids = fields.Text(
        help="Transactions and problems that already have a note.",
        readonly=True,
    )
    output_ids = fields.One2many("payment.bsv.output", "invoice_id", string="Outputs", readonly=True)
    refund_ids = fields.One2many("payment.bsv.refund", "invoice_id", string="Refunds", readonly=True)

    rate_credit = fields.Char(compute="_compute_rate_credit")

    def write(self, vals):
        """Only the module itself (superuser) changes the stored payment data."""
        if not self.env.su and not self._bsv_locked_fields().isdisjoint(vals):
            raise AccessError(self.env._(
                "You are not allowed to modify '%(document_kind)s' (%(document_model)s) records.",
                document_kind=self.env["ir.model"].sudo()._get(self._name).name,
                document_model=self._name))
        return super().write(vals)

    @api.model
    def _bsv_locked_fields(self):
        return {
            name for name, field in self._fields.items()
            if field.readonly and field.store
            and not name.startswith("message_")}

    @api.depends("rate")
    def _compute_exchange_rate(self):
        for invoice in self:
            try:
                invoice.exchange_rate = float(invoice.rate or 0)
            except ValueError:
                invoice.exchange_rate = 0

    @api.depends("rate_source")
    def _compute_rate_credit(self):
        """The line shown under the exchange rate when the price source asks for a credit."""
        for invoice in self:
            invoice.rate_credit = CREDIT_TEXT.get(invoice.rate_source, False)

    @api.depends("status", "exception", "held", "noted_txids")
    def _compute_unusual(self):
        """The Unusual filter: Invalid, any exception, a payment Odoo cannot register, or a
        transaction that got a note of its own."""
        for invoice in self:
            invoice.unusual = bool(
                invoice.status == "invalid" or invoice.exception != "none"
                or invoice.held != "none" or invoice.noted_txids)

    def _bsv_record(self, target_seq):
        """Queue the transaction for processing (`_record`, then the caller commits)."""
        self.ensure_one()
        tx = self.transaction_id
        tx._record({
            "reference": tx.reference, "bsv_seq": target_seq, "bsv_target": self.odoo_target})

    def _bsv_returned(self, status, held, received):
        """Whether done refunds returned all that a held payment received, never accepted."""
        self.ensure_one()
        return bool(
            status == "settled" and held != "none" and not self.accepted_at
            and received > 0 and self.refunded_sats >= received)

    def _bsv_end_returned_payment(self, direct=False):
        """End the Odoo transaction of a held payment when refunds returned all of it.

        Odoo refuses to book it, so the transaction is cancelled instead.
        With `direct` the caller's cursor writes and commits.
        """
        self.ensure_one()
        self.invalidate_recordset()
        if not self._bsv_returned(self.status, self.held, int(self.received_sats or 0)):
            return
        values = {"held": "none", "odoo_target": "cancel"}
        if direct:
            values["odoo_target_seq"] = self.odoo_target_seq + 1
            self.write(values)
            self._bsv_record(values["odoo_target_seq"])
        else:
            self._bsv_apply_target(values, release=True)

    def _bsv_apply_target(self, values, settle_outputs=False, notify=False, decision=None,
                          release=False):
        """Change the Odoo target and let Odoo process it now (merchant buttons).

        `values` holds `odoo_target` and any other fields to write. The write, the queued
        payment data and the commit happen on a new cursor, because Odoo's processing job
        runs on its own cursor and cannot see uncommitted payment data. Then the caller's
        cursor runs the processing job. With `settle_outputs`, every counted output that is
        not gone is marked as counted at settlement in the same step, and the flag is cleared on
        every other output. With `notify`, the
        note on the linked documents is written from the same new cursor, so it reads the new state.
        With `decision`, the row is locked on the new cursor and the decision is checked again
        on its fresh state, so a check that committed in between is not overwritten.
        With `release`, the row is locked the same way and nothing is written when the payment
        was accepted or changed meanwhile (the refunds that cover it are the caller's own).
        """
        self.ensure_one()
        values = dict(values)
        if values.get("odoo_target") not in ("draft", "pending", "done", "cancel", "error"):
            raise ValueError("odoo_target is needed")
        tx = self.transaction_id.sudo()
        context = {key: value for key, value in self.env.context.items() if key in ("lang", "tz")}
        context["allowed_company_ids"] = [tx.company_id.id]
        with self.env.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, context)
            invoice = env["payment.bsv.invoice"].browse(self.id)
            if decision:
                cr.execute("SELECT id FROM payment_bsv_invoice WHERE id = %s FOR NO KEY UPDATE", (self.id,))
                invoice._bsv_require_decision(decision)
            if release:
                cr.execute("SELECT id FROM payment_bsv_invoice WHERE id = %s FOR NO KEY UPDATE", (self.id,))
                if invoice.status != "settled" or invoice.held == "none" or invoice.accepted_at:
                    return
            values["odoo_target_seq"] = invoice.odoo_target_seq + 1
            invoice.write(values)
            if settle_outputs:
                counted = invoice.output_ids.filtered(lambda o: o.counted and not o.gone)
                counted.write({"counted_at_settlement": True})
                (invoice.output_ids - counted).filtered("counted_at_settlement").write(
                    {"counted_at_settlement": False})
            if decision:
                invoice._bsv_mark_noted()
            invoice._bsv_record(values["odoo_target_seq"])
            if notify:
                try:
                    with cr.savepoint():
                        invoice.with_company(invoice.company_id)._bsv_notify()
                except Exception:  # noqa: BLE001 - a failed note must not undo the decision
                    _logger.exception("Writing the note for payment %s failed.", invoice.reference)
        self.env.invalidate_all()
        self.env["payment.transaction"].sudo()._run_processing()
