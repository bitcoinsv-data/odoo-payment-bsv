"""What differs per sales channel: the point of sale rule for Mark as settled."""

from odoo import models
from odoo.exceptions import UserError
from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)

POS_CLOSED = _lt("You cannot edit a payment for a posted order.")


class PaymentBsvInvoice(models.Model):
    _inherit = "payment.bsv.invoice"

    def _bsv_refuse_closed_pos_order(self):
        """"Mark as settled" is refused where Odoo refuses the payment: on a posted or invoiced
        POS order. The merchant returns the money with "Refund" instead.
        """
        self.ensure_one()
        if self.transaction_id.sudo()._bsv_pos_order_closed():
            raise UserError(self.env._(POS_CLOSED))
