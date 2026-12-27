"""Merchant buttons on a Bitcoin SV payment: Mark as settled and Mark as invalid."""

import logging

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain
from odoo.tools.misc import formatLang
from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)
_logger = logging.getLogger(__name__)

NOT_AVAILABLE = _lt("This action isn't available for this document.")
DECISIONS = {
    "settle": "Mark as settled",
    "invalid": "Mark as invalid",
}
SATS_PER_COIN = 100000000


class PaymentBsvInvoice(models.Model):
    _inherit = "payment.bsv.invoice"

    refunded_sats = fields.Float(
        string="Refunded (sats)", digits=(16, 0), compute="_compute_decisions",
        help="The received satoshis that the done refunds cover.",
    )
    bsv_can_settle = fields.Boolean(compute="_compute_decisions")
    bsv_can_invalidate = fields.Boolean(compute="_compute_decisions")
    # Shown with the currency code.
    expected_bsv = fields.Char(string="Total Price", compute="_compute_bsv_amounts")
    received_bsv = fields.Char(string="Amount Paid", compute="_compute_bsv_amounts")
    is_test = fields.Boolean(string="Test", compute="_compute_is_test", store=True)
    document_refs = fields.Char(
        string="Source Document", compute="_compute_document_refs", search="_search_document_refs",
    )

    # === COMPUTE METHODS === #

    @api.depends(
        "status", "exception", "received_sats", "refund_ids.state", "refund_ids.sats_due",
        "refund_ids.covered_sats")
    def _compute_decisions(self):
        """Which buttons show, and `refunded_sats` they depend on."""
        for invoice in self:
            refunded = sum(
                claim.covered_sats or claim.sats_due
                for claim in invoice.refund_ids.filtered(lambda c: c.state == "done"))
            invoice.refunded_sats = refunded
            invoice.bsv_can_settle = invoice.status in ("new", "processing", "expired", "invalid")
            invoice.bsv_can_invalidate = (
                invoice.status in ("new", "processing", "expired")
                or (invoice.status == "settled" and invoice.exception == "marked"))

    @api.depends("expected_sats", "received_sats")
    @api.depends_context("lang")
    def _compute_bsv_amounts(self):
        for invoice in self:
            invoice.expected_bsv = invoice._bsv_coin_text(invoice.expected_sats)
            invoice.received_bsv = invoice._bsv_coin_text(invoice.received_sats)

    def _bsv_coin_text(self, sats):
        """Satoshis as "1.00762558 BSV", in the number format of the user's language."""
        return "%s BSV" % formatLang(self.env, (sats or 0) / SATS_PER_COIN, digits=8)

    @api.depends("is_live")
    def _compute_is_test(self):
        for invoice in self:
            invoice.is_test = not invoice.is_live

    def _compute_document_refs(self):
        for invoice in self:
            names = []
            for records in invoice.transaction_id.sudo()._bsv_documents():
                # An optional module that is not installed gives an empty set of another model.
                if records:
                    names += records.mapped("name")
            invoice.document_refs = ", ".join(filter(None, names)) or False

    @api.model
    def _search_document_refs(self, operator, value):
        """Search the linked sale order, invoice or point of sale order by its name."""
        fields_of_tx = self.env["payment.transaction"]._fields
        paths = ["invoice_ids.name"]
        if "sale_order_ids" in fields_of_tx:
            paths.append("sale_order_ids.name")
        if "pos_order_id" in fields_of_tx:
            paths.append("pos_order_id.name")
        # The transactions are found with the system user: a billing user may read invoices and sale
        # orders but not point of sale orders. The outer search still applies the access rules of
        # the BSV payments, and the list shows the same names to this user already.
        found = self.env["payment.transaction"].sudo()._search(
            Domain.OR([Domain(path, operator, value) for path in paths]))
        return Domain("transaction_id", "in", found)

    # === BUTTONS === #

    def action_bsv_mark_settled(self):
        return self._bsv_decide("settle")

    def action_bsv_mark_invalid(self):
        return self._bsv_decide("invalid")

    def _bsv_require_billing(self):
        """Billing users may decide and refund.

        Odoo's own access error answers a user outside the group. Everything after the check
        runs as the system user.
        """
        self.env(su=False)["payment.transaction"].check_access("write")

    def _bsv_require_decision(self, decision):
        """The refusals for one decision."""
        self.ensure_one()
        if decision not in DECISIONS:
            raise UserError(self.env._(NOT_AVAILABLE))
        if decision == "settle":
            self._bsv_refuse_closed_pos_order()
        allowed = {
            "settle": self.bsv_can_settle,
            "invalid": self.bsv_can_invalidate,
        }[decision]
        if not allowed:
            raise UserError(self.env._(NOT_AVAILABLE))

    def _bsv_decide(self, decision):
        """Carry out a decision at once, with no dialog.

        No note of its own: Odoo's chatter line and the state message cover it, so `note_key`
        already holds the key of the status written here.
        """
        self.ensure_one()
        self._bsv_require_billing()
        self._bsv_require_decision(decision)
        now = fields.Datetime.now()
        values = {"accepted_by": self.env.user.id, "accepted_at": now}
        settle_outputs = False
        if decision == "settle":
            # The invoice goes back under the watch, which the next check ends when it can.
            values.update(
                status="settled", exception="marked", held="none", settled_at=now,
                odoo_target="done", watching=True, next_check_at=now, note_key="settled/marked")
            settle_outputs = True
        else:
            values.update(
                status="invalid", exception="marked", held="none", odoo_target="error",
                note_key="invalid/marked")
        self._bsv_apply_target(
            values, settle_outputs=settle_outputs, notify=True, decision=decision)
        return True

    def _bsv_mark_settled_by_odoo(self):
        """Odoo's "Mark as Confirmed" set the transaction done: the payment shows Settled (Marked).

        No note: Odoo wrote its own message. A payment that is settled already only
        loses its hold.
        """
        self.ensure_one()
        invoice = self.sudo()
        now = fields.Datetime.now()
        if invoice.status == "settled":
            if invoice.held != "none":
                invoice.write({
                    "held": "none", "odoo_target": "done",
                    "odoo_target_seq": invoice.odoo_target_seq + 1})
            return
        invoice.write({
            "status": "settled", "exception": "marked", "held": "none", "settled_at": now,
            "accepted_by": self.env.user.id, "accepted_at": now, "odoo_target": "done",
            "odoo_target_seq": invoice.odoo_target_seq + 1, "watching": True,
            "next_check_at": now, "note_key": "settled/marked"})
        counted = invoice.output_ids.filtered(lambda o: o.counted and not o.gone)
        counted.write({"counted_at_settlement": True})
        (invoice.output_ids - counted).filtered("counted_at_settlement").write(
            {"counted_at_settlement": False})
        invoice._bsv_mark_noted()
