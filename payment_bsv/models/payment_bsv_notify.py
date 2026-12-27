"""State messages and the notes on the linked documents."""

import logging
from datetime import timedelta

from odoo import models
from odoo.tools.translate import LazyTranslate

from ..bsv_core import lifecycle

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
TEXT_RECEIVED = _lt(
    "A payment of %(amount)s was detected. Transaction ID: %(txid)s. Total paid: %(total)s.")
TEXT_CONFIRMED = _lt(
    "The transaction %(txid)s of %(amount)s has been confirmed. Total paid: %(total)s.")
TEXT_UNCHECKED = _lt("The transaction %s could not be verified. Please check the payment manually.")
TEXT_NOT_REGISTERED = _lt("The payment was received, but Odoo could not record it.")
TEXT_MANY = _lt("Address %s has more than 50 payments, only the first 50 will be counted.")
TEXT_PAGES = _lt("Address %s has too many transactions. Please check the payment manually.")
# The statuses in which money that arrives gets a note of its own.
CLOSED = ("settled", "expired", "invalid")
# A transaction gets this long to be counted before a note names it as not checked.
UNCHECKED_AFTER = timedelta(hours=1)
# Limits of the outside services, in the server log.
LOG_LINES = {
    "large": "A transaction to address %s is too large to check.",
    "many": "Address %s has more than 50 payments, only the first 50 will be counted.",
    "pages": "Address %s has too many transactions.",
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
        """Status and exception: each change of one of them is a note on the documents."""
        self.ensure_one()
        return "/".join([self.status, self.exception])

    # === SENDING === #

    def _bsv_notify(self, notes=()):
        """Log lines, the replaced lines and the notes on the linked documents."""
        self.ensure_one()
        for note in sorted(notes):
            if note in LOG_LINES:
                _logger.warning(LOG_LINES[note], self.address)
        self._bsv_note_replaced()
        key = self._bsv_note_key()
        if key != self.note_key:
            message = self._bsv_state_message()
            if self.held != "none":
                message = "%s%s %s" % (
                    PREFIX, self.env._(TEXT_NOT_REGISTERED), self.env._(TEXT_POS_CLOSED))
            if message:
                self._bsv_tell(message)
            self.note_key = key
        if self.status in CLOSED:
            self._bsv_note_more_money()
        self._bsv_note_unchecked(notes)
        if self._bsv_not_registered():
            self._bsv_tell_once("unregistered", self.env._(TEXT_NOT_REGISTERED))

    def _bsv_tell(self, message):
        """Write a note on the documents of this payment: orders, customer invoices and point of
        sale orders. With none left it goes on the payment record."""
        self.ensure_one()
        tx = self.transaction_id.sudo()
        tx._log_message_on_linked_documents(message)
        sale_orders, invoices, pos_order = tx._bsv_documents()
        if pos_order:
            pos_order.message_post(body=message)
        elif not (sale_orders or invoices):
            self.message_post(body=message, subtype_xmlid="mail.mt_note")

    def _bsv_told(self):
        """What already has a note of its own: transaction ids, and names of what happened."""
        return (self.noted_txids or "").split()

    def _bsv_tell_once(self, name, text):
        """Write a note that is due only once for `name`: a transaction, or what happened."""
        told = self._bsv_told()
        if name not in told:
            self._bsv_tell(PREFIX + text)
            self.noted_txids = " ".join(told + [name])

    def _bsv_noted_with_status(self):
        """The money the current status speaks of: every payment that counts.

        Invalid means that a payment did not confirm in time, so there only confirmed money is meant.
        """
        self.ensure_one()
        kept = self.output_ids.filtered(lambda o: o.counted and not lifecycle._dropped(o))
        if self.status == "invalid":
            policy = self.speed_policy or "1"
            kept = kept.filtered(lambda o: lifecycle._settle_condition(o, policy))
        return kept

    def _bsv_mark_noted(self):
        """The status was just changed, and its note speaks of the money that is here now: this money
        gets no note of its own later."""
        self._bsv_noted_with_status().write({"noted": True})

    def _bsv_note_more_money(self):
        """One note for each transaction that arrived after the payment was closed.

        A payment that vanished and comes back is told again, except the one that settled the
        payment.
        """
        self.output_ids.filtered(
            lambda o: o.noted and not o.counted_at_settlement and lifecycle._dropped(o)
        ).write({"noted": False})
        new = self._bsv_noted_with_status().filtered(lambda o: not o.noted)
        for txid in dict.fromkeys(new.mapped("txid")):
            outs = new.filtered(lambda o: o.txid == txid)
            confirmed = self.status == "invalid" and min(outs.mapped("confirmations")) >= 1
            text = TEXT_CONFIRMED if confirmed else TEXT_RECEIVED
            self._bsv_tell(PREFIX + self.env._(text) % {
                "amount": self._bsv_coin_text(sum(outs.mapped("sats"))), "txid": txid,
                "total": self._bsv_coin_text(self.received_sats)})
            outs.write({"noted": True})
            told = self._bsv_told()
            if txid not in told:
                self.noted_txids = " ".join(told + [txid])

    def _bsv_note_unchecked(self, notes):
        """Name the transactions that may hold money and cannot be counted."""
        for txid in filter(None, (self.large_txids or "").split(",")):
            self._bsv_tell_once(txid, self.env._(TEXT_UNCHECKED) % txid)
        for name, text in (("many", TEXT_MANY), ("pages", TEXT_PAGES)):
            if name in notes:
                self._bsv_tell_once(name, self.env._(text) % self.address)
        now = self.last_check_at
        if not now or now < self.monitoring_ends_at or self.status == "new":
            return  # A New payment still waits for it.
        for txid, listed_at in sorted(self._bsv_uncounted().items()):
            if not self.watching or listed_at <= now - UNCHECKED_AFTER:
                self._bsv_tell_once(txid, self.env._(TEXT_UNCHECKED) % txid)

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
