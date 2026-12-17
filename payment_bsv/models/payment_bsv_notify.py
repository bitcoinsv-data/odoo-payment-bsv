"""State messages and the note on the linked documents when the status changes."""

import logging

from odoo import models
from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)
_logger = logging.getLogger(__name__)

PREFIX = "Bitcoin SV: "
TEXT_PROCESSING = _lt("Your payment has been received and is now processing.")
TEXT_OVERPAID = _lt("This is an overpayment of the initial amount.")
TEXT_MARKED = _lt("Manually confirmed by the user.")
TEXT_POS_CLOSED = _lt("You cannot edit a payment for a posted order.")
TEXT_EXPIRED = _lt("Invoice Expired")
TEXT_EXPIRED_PARTIAL = _lt("Invoice expired with partial payments")
TEXT_PAID_LATE = _lt("Invoice was paid after expiration")
TEXT_INVALID = _lt("Invoice has payments that failed to confirm on time")
TEXT_REPLACED = _lt("The transaction %s has been replaced.")
# Limits of the outside services: server log only.
LOG_LINES = {
    "large": "A transaction to address %s is too large to check.",
    "many": "More than 50 payments reached address %s. Only the first 50 are counted.",
    "pages": "Address %s has more transactions than can be checked.",
}


class PaymentBsvInvoice(models.Model):
    _inherit = "payment.bsv.invoice"

    # === STATE MESSAGE === #

    def _bsv_state_message(self):
        """The state message of the Odoo transaction and the note on the documents, or False.

        Each text starts with the prefix "Bitcoin SV: ". A plain
        Settled payment and New have none.
        """
        self.ensure_one()
        env = self.env
        text = False
        if self.status == "processing":
            text = env._(TEXT_PROCESSING)
        elif self.status == "settled":
            if self.held != "none":
                text = env._(TEXT_POS_CLOSED)
            elif self.exception == "paid_over":
                text = env._(TEXT_OVERPAID)
            elif self.exception == "marked":
                text = env._(TEXT_MARKED)
        elif self.status == "expired":
            if self.exception == "paid_partial":
                text = env._(TEXT_EXPIRED_PARTIAL)
            elif self.exception == "paid_late":
                text = env._(TEXT_PAID_LATE)
            else:
                text = env._(TEXT_EXPIRED)
        elif self.status == "invalid":
            text = env._(TEXT_INVALID)
        return PREFIX + text if text else False

    def _bsv_note_key(self):
        """Status and exception: a note goes on the documents only when one of them changes."""
        self.ensure_one()
        return "/".join([self.status, self.exception])

    # === SENDING === #

    def _bsv_notify(self, notes=()):
        """Log lines, the replaced lines and a note on the linked documents."""
        self.ensure_one()
        for note in sorted(notes):
            if note in LOG_LINES:
                _logger.warning(LOG_LINES[note], self.address)
        self._bsv_note_replaced()
        key = self._bsv_note_key()
        if key != self.note_key:
            message = self._bsv_state_message()
            if message:
                self.transaction_id.sudo()._log_message_on_linked_documents(message)
            self.note_key = key

    def _bsv_note_replaced(self):
        """Write "The transaction <txid> has been replaced." once for each dropped transaction.

        A counted transaction is dropped when it vanished or a conflict was reported for it
        and it has no confirmation. The line goes on the payment record only: no alert.
        """
        self.ensure_one()
        for txid in dict.fromkeys(self.output_ids.mapped("txid")):
            outs = self.output_ids.filtered(lambda o: o.txid == txid and o.counted)
            if not outs:
                continue
            dropped = any(
                o.gone or (o.double_spend_state == "conflict" and o.confirmations < 1) for o in outs)
            noted = all(o.replaced_noted for o in outs)
            if dropped and not noted:
                self.message_post(
                    body=self.env._(TEXT_REPLACED) % txid, subtype_xmlid="mail.mt_note")
                outs.write({"replaced_noted": True})
            elif not dropped and any(o.replaced_noted for o in outs):
                outs.write({"replaced_noted": False})
