"""The Refund dialog of an unbooked claim: the options with their amounts."""

from decimal import Decimal, InvalidOperation

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..bsv_core import amounts as core_amounts
from ..bsv_core import bip21 as core_bip21
from ..models.payment_bsv_refund import NOT_AVAILABLE_TEXT, RUNNING_STATUSES

OPTIONS = [
    ("overpaid", "Overpaid amount"),
    ("rate_then", "The crypto currency price, at the rate the invoice got paid."),
    ("current_rate", "The crypto currency price, at the current rate."),
    ("fiat", "The invoice currency, at the rate when the refund will be sent."),
    ("custom", "Custom amount"),
]


class PaymentBsvRefundDialog(models.TransientModel):
    _name = "payment.bsv.refund.dialog"
    _description = "Refund a Bitcoin SV payment"

    invoice_id = fields.Many2one("payment.bsv.invoice", string="Payment", required=True)
    option = fields.Selection(OPTIONS, required=True)
    custom_amount = fields.Char(string="Custom amount", compute="_compute_custom", store=True, readonly=False)
    custom_currency = fields.Char(string="Currency", compute="_compute_custom", store=True, readonly=False)
    deduction = fields.Float(
        string="Deduction (%)", digits=(5, 2), default=0,
        help="Optional: Specify the percentage by which to reduce the refund, e.g. as processing "
             "charge or to compensate for the mining fee.")
    overpay_warning = fields.Boolean(compute="_compute_overpay_warning")
    options = fields.Html(compute="_compute_content", sanitize=False)
    refunded_amount = fields.Char(string="Refunded Amount", compute="_compute_content")

    @api.model_create_multi
    def create(self, vals_list):
        """Start with the first option the payment offers."""
        for vals in vals_list:
            if not vals.get("option") and vals.get("invoice_id"):
                invoice = self.env["payment.bsv.invoice"].browse(vals["invoice_id"])
                invoice.check_access("read")
                options = self.env["payment.bsv.refund"]._bsv_options(invoice)
                vals["option"] = options[0][0] if options else "custom"
        return super().create(vals_list)

    @api.depends("invoice_id")
    def _compute_custom(self):
        for wizard in self:
            wizard.invoice_id.check_access("read")
            _basis, value = self.env["payment.bsv.refund"]._bsv_custom_basis(wizard.invoice_id.sudo())
            wizard.custom_amount = format(value, "f") if value else False
            wizard.custom_currency = wizard.invoice_id.currency_id.name

    @api.depends("invoice_id", "option", "custom_amount", "custom_currency")
    def _compute_overpay_warning(self):
        """A custom amount above what was paid, in satoshis or in the order currency."""
        for wizard in self:
            wizard.overpay_warning = False
            if wizard.option != "custom" or not wizard.custom_amount:
                continue
            wizard.invoice_id.check_access("read")
            basis, value = self.env["payment.bsv.refund"]._bsv_custom_basis(wizard.invoice_id.sudo())
            code = (wizard.custom_currency or "").strip().upper()
            try:
                amount = Decimal(str(wizard.custom_amount))
            except InvalidOperation:
                continue
            if not amount.is_finite():
                continue
            if code == "BSV":
                sats = core_amounts.bsv_to_sats(amount)
                wizard.overpay_warning = bool(basis) and sats is not None and sats > basis
            elif code == wizard.invoice_id.currency_id.name:
                wizard.overpay_warning = bool(value) and amount > value

    @api.depends("invoice_id")
    def _compute_content(self):
        for wizard in self:
            invoice = wizard.invoice_id
            invoice.check_access("read")
            rows = Markup("").join(
                Markup("<tr><td><strong>%s</strong></td><td>%s</td></tr>") % (label, text)
                for _key, label, text in self.env["payment.bsv.refund"]._bsv_options(invoice))
            wizard.options = Markup("<table class='table table-sm'>%s</table>") % rows
            refunded = sum(
                int(claim.sats_due) for claim in invoice.sudo().refund_ids if claim.state == "done")
            wizard.refunded_amount = (
                "%s BSV" % core_bip21.format_amount(refunded) if refunded else False)

    def action_confirm(self):
        self.ensure_one()
        invoice = self.invoice_id
        invoice._bsv_require_billing()
        if (invoice.status in RUNNING_STATUSES or invoice.settled_sats <= 0
                or invoice.refunded_sats >= invoice.settled_sats):
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        if invoice.transaction_id.state == "done" and self.option != "overpaid" and not (
                self.option == "custom"
                and self.env["payment.bsv.refund"]._bsv_extra_after_settled(invoice.sudo()) > 0):
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        claim = self.env["payment.bsv.refund"]._bsv_create_claim(
            invoice, "unbooked", self.option, deduction=self.deduction,
            custom_amount=self.custom_amount if self.option == "custom" else None,
            custom_currency=self.custom_currency if self.option == "custom" else None)
        return {
            "type": "ir.actions.act_window",
            "res_model": "payment.bsv.refund",
            "res_id": claim.id,
            "view_mode": "form",
            "target": "current",
        }
