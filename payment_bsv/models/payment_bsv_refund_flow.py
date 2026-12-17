"""The Refund button on a Bitcoin SV payment and the refund transaction hooks."""

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .payment_bsv_refund import CREATED_TEXT, NOT_AVAILABLE_TEXT, OPEN_STATES, PREFIX, RUNNING_STATUSES


class PaymentBsvInvoice(models.Model):
    _inherit = "payment.bsv.invoice"

    bsv_can_refund = fields.Boolean(compute="_compute_can_refund")

    @api.depends(
        "received_sats", "settled_sats", "expected_sats", "refunded_sats", "refund_ids.state",
        "refund_ids.overpaid_sats", "refund_ids.covered_sats", "refund_ids.sats_due",
        "refund_ids.kind", "exception", "status", "transaction_id.state")
    def _compute_can_refund(self):
        """The Refund button shows for money received and not yet fully returned.

        Never while the payment is New or Processing. A done transaction offers only the
        part above the order (or the extra money that arrived after Settled), so the button
        shows only while some of it is not yet returned.
        An active refund does not hide it: the button opens that refund.
        """
        claims = self.env["payment.bsv.refund"]
        for invoice in self:
            invoice.bsv_can_refund = bool(
                invoice.settled_sats > 0
                and invoice.refunded_sats < invoice.settled_sats
                and invoice.status not in RUNNING_STATUSES
                and (invoice.transaction_id.state != "done" or (
                    claims._bsv_has_overpaid_part(invoice) and claims._bsv_overpaid(invoice) > 0)
                    or claims._bsv_extra_after_settled(invoice) > 0))

    def action_bsv_refund(self):
        """Open the active refund, or the refund dialog: the options with their amounts."""
        self.ensure_one()
        self._bsv_require_billing()
        if not self.bsv_can_refund:
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        active = self.sudo().refund_ids.filtered(lambda c: c.state in OPEN_STATES)[:1]
        if active:
            return {
                "type": "ir.actions.act_window",
                "res_model": "payment.bsv.refund",
                "res_id": active.id,
                "view_mode": "form",
                "target": "current",
            }
        wizard = self.env["payment.bsv.refund.dialog"].create({"invoice_id": self.id})
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("How much to refund?"),
            "res_model": "payment.bsv.refund.dialog",
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
        }


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    def _send_refund_request(self):
        """Override of `payment`: a refund is a claim the customer fills in with an address.

        Nothing is sent to a service. The claim and the pending state are created together and
        roll back together. A refusal is raised as a ValidationError:
        Odoo then sets the refund transaction to Error with the reason and shows its red
        notice. Any other exception goes up and Odoo rolls the action back.
        """
        if self.provider_code != "bsv":
            return super()._send_refund_request()
        try:
            with self.env.cr.savepoint():
                claim = self._bsv_create_booked_claim()
                safe = self.with_context(payment_safe_write=True)
                safe.write({"bsv_refund_link": claim.claim_url})
                safe._set_pending(state_message=PREFIX + self.env._(CREATED_TEXT))
        except (ValidationError, AccessError):
            raise
        except UserError as error:
            raise ValidationError(PREFIX + str(error.args[0])) from error

    def _bsv_create_booked_claim(self):
        """The claim of this refund transaction: a full refund pays the provider's Refund Variant,
        a smaller amount is a custom amount in the order currency, with no deduction."""
        self.ensure_one()
        source = self.source_transaction_id.sudo()
        invoice = source._bsv_invoice()
        if not invoice:
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        booked = abs(self.amount)
        before = booked
        refunded = sum(
            abs(child.amount) for child in source.child_transaction_ids
            if child.operation == "refund" and child.state == "done")
        # Amounts are compared at the precision of the currency.
        if source.currency_id.compare_amounts(before, source.amount - refunded) < 0:
            option = "custom"
        else:
            option = invoice.provider_id.sudo().bsv_refund_variant or "fiat"
        return self.env["payment.bsv.refund"]._bsv_create_claim(
            invoice, "booked", option, odoo_amount=booked, before_amount=before,
            transaction=self)
