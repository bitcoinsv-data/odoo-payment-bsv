from odoo import api, fields, models

from ..models.payment_bsv_refund import OPEN_STATES


class PaymentRefundWizard(models.TransientModel):
    _inherit = "payment.refund.wizard"

    bsv_open_claim_id = fields.Many2one(
        "payment.bsv.refund", string="Active refund", compute="_compute_bsv_open_claim",
    )

    @api.depends("transaction_id")
    def _compute_bsv_open_claim(self):
        """The active refund of a Bitcoin SV payment: the wizard opens it instead of a second one."""
        for wizard in self:
            claim = self.env["payment.bsv.refund"]
            tx = wizard.transaction_id.sudo()
            if tx.provider_code == "bsv":
                claim = claim.sudo().search([
                    ("invoice_id.transaction_id", "=", tx.id),
                    ("state", "in", OPEN_STATES),
                ], limit=1)
            wizard.bsv_open_claim_id = claim

    def action_refund(self):
        """Odoo's own refund. For a Bitcoin SV payment with an active refund, open that refund.

        A full refund pays what the provider's Refund Variant says. Any smaller amount is a custom
        amount in the order currency, with no deduction.
        """
        self.ensure_one()
        if self.bsv_open_claim_id:
            return {
                "type": "ir.actions.act_window",
                "res_model": "payment.bsv.refund",
                "res_id": self.bsv_open_claim_id.id,
                "view_mode": "form",
                "target": "current",
            }
        return super().action_refund()
