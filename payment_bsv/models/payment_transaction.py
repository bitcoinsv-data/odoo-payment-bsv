import logging
import random
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import psycopg2.errors

from odoo import api, fields, models
from odoo.addons.payment import utils as payment_utils
from odoo.exceptions import ConcurrencyError, UserError, ValidationError
from odoo.tools.translate import LazyTranslate

from ..bsv_core import amounts as core_amounts
from ..bsv_core import lifecycle
from ..bsv_core.services import MAX_ADDRESSES
from .payment_bsv_service import ADDRESS_CHECK_ORDER

_lt = LazyTranslate(__name__)
_logger = logging.getLogger(__name__)

# The text for a payment that cannot start, shown after the Bitcoin SV prefix. Odoo shows it
# in its own "Payment processing failed" dialog; the details stay in the server log.
NOT_CREATED = _lt("Technical error. Please try again later.")
NO_ADDRESS_LOG = "Bitcoin SV payment %s could not be created: no unused address was found."
INDEX_TRIES = 5
# Addresses read ahead in one history call: the bulk routes take 20.
LOOK_AHEAD = MAX_ADDRESSES
# Indexes one hand-out may go through, skipped ones included.
MAX_ATTEMPTS = 1000
# The first hardened index: receive addresses stay below it.
MAX_INDEX = 2 ** 31
# A concurrency error is never turned into "not available": Odoo's HTTP layer retries the request.
CONCURRENCY_ERRORS = (
    psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable, ConcurrencyError)


def _still_needed(addresses, result):
    """The addresses no service answered for yet, in order, up to the first one with no history."""
    needed = []
    for address in addresses:
        known = result.get(address)
        if known is False:
            break
        if known is None:
            needed.append(address)
    return needed


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    bsv_refund_link = fields.Char(
        string="Share Link", copy=False, readonly=True,
        help="The customer needs to enter their address and claim the refund.")

    bsv_invoice_id = fields.Many2one(
        "payment.bsv.invoice", string="Invoice ID", compute="_compute_bsv_invoice_id")
    bsv_status = fields.Char(string="Payment Status", compute="_compute_bsv_invoice_id")

    def _compute_bsv_invoice_id(self):
        """The BSV payment of the transaction, and its status with the exception, as "Expired (Paid late)"."""
        invoices = self.env["payment.bsv.invoice"].sudo().search(
            [("transaction_id", "in", self.ids)]) if self.ids else self.env["payment.bsv.invoice"]
        by_transaction = {invoice.transaction_id.id: invoice for invoice in invoices}
        statuses = dict(invoices._fields["status"]._description_selection(self.env))
        exceptions = dict(invoices._fields["exception"]._description_selection(self.env))
        for tx in self:
            invoice = by_transaction.get(tx.id)
            tx.bsv_invoice_id = invoice
            if invoice and invoice.exception != "none":
                tx.bsv_status = "%s (%s)" % (
                    statuses[invoice.status], exceptions[invoice.exception])
            else:
                tx.bsv_status = statuses[invoice.status] if invoice else False

    def _bsv_documents(self):
        """Return `(sale_orders, invoices, pos_order)` linked to this transaction.

        `sale` and `pos_online_payment` are optional, so a missing module gives an empty set.
        """
        self.ensure_one()
        empty = self.browse()
        sale_orders = self.sale_order_ids if "sale_order_ids" in self._fields else empty
        invoices = self.invoice_ids if "invoice_ids" in self._fields else empty
        pos_order = self.pos_order_id if "pos_order_id" in self._fields else empty
        return sale_orders, invoices, pos_order

    @api.ondelete(at_uninstall=False)
    def _unlink_except_bsv_address_in_use(self):
        """The payment record goes with its transaction, and nobody would see the money that
        reaches its address."""
        invoices = self.env["payment.bsv.invoice"].sudo().search([("transaction_id", "in", self.ids)])
        if invoices.filtered(lambda i: i.watching or i.received_sats or i.output_ids or i.large_txids):
            raise UserError(self.env._(
                "You cannot delete this transaction, as its Bitcoin SV address has received a "
                "payment or is still monitored for payments."))

    # === ADDRESS HAND-OUT === #

    def _get_specific_rendering_values(self, processing_values):
        """Override of `payment`: give the customer a new address and a payment record."""
        if self.provider_code != "bsv":
            return super()._get_specific_rendering_values(processing_values)
        try:
            return self._bsv_hand_out()
        except (ValidationError,) + CONCURRENCY_ERRORS:
            raise
        except Exception:
            _logger.exception("Bitcoin SV address hand-out failed for %s.", self.reference)
            raise ValidationError("Bitcoin SV: " + self.env._(NOT_CREATED))

    def _bsv_hand_out(self):
        self.ensure_one()
        tx = self.sudo()
        provider = tx.provider_id
        # Only the online redirect operation is supported (tokenization and validation are off).
        if tx.operation != "online_redirect":
            raise ValidationError("Bitcoin SV: " + self.env._(NOT_CREATED))
        # Every gate must hold.
        reason = provider._bsv_unavailable_reason(tx.currency_id)
        if reason:
            _logger.info("Bitcoin SV payment %s could not be created: %s", tx.reference, reason)
            raise ValidationError("Bitcoin SV: " + self.env._(NOT_CREATED))
        # The rate and the amounts are fixed for the life of the payment.
        rate, rate_source, rate_time = self.env["payment.bsv.rate"].sudo().get_rate_info(
            provider, tx.currency_id.name)
        if rate is None:
            _logger.info("Bitcoin SV payment %s could not be created: no exchange rate.", tx.reference)
            raise ValidationError("Bitcoin SV: " + self.env._(NOT_CREATED))
        fiat = Decimal(str(tx.amount))
        expected_sats = core_amounts.sats_for(fiat, rate)
        threshold = core_amounts.threshold_sats(
            fiat, rate, Decimal(str(provider.bsv_payment_tolerance or 0)))
        # A fresh address that has no history.
        key = provider.bsv_key_id
        index, address = tx._bsv_new_address(key)
        # The payment record.
        chain = self.env["payment.bsv.chain"].sudo().search([("network", "=", key.network)], limit=1)
        now = fields.Datetime.now()
        expires_at = now + timedelta(minutes=provider.bsv_invoice_expiration)
        monitoring_ends_at = expires_at + timedelta(minutes=provider.bsv_monitoring_expiration)
        self.env["payment.bsv.invoice"].sudo().create({
            "transaction_id": tx.id,
            "key_id": key.id,
            "derivation_index": index,
            "address": address,
            "network": key.network,
            "is_live": provider.is_live,
            "currency_id": tx.currency_id.id,
            "fiat_amount": tx.amount,
            "rate": format(rate, "f"),
            "rate_source": rate_source,
            "rate_time": rate_time,
            "expected_sats": expected_sats,
            "threshold_sats": threshold,
            "received_sats": 0,
            "speed_policy": provider.bsv_speed_policy,
            "tolerance": provider.bsv_payment_tolerance,
            "invoice_expiration": provider.bsv_invoice_expiration,
            "monitoring_expiration": provider.bsv_monitoring_expiration,
            "created_at": now,
            "expires_at": expires_at,
            "monitoring_ends_at": monitoring_ends_at,
            "issued_height": chain.agreed_height,
            "expiry_height": chain.agreed_height,
            "status": "new",
            "odoo_target": "draft",
            "next_check_at": now,
        })
        # The scheduled check is triggered one minute before expiry, 10 seconds after it and at the
        # end of monitoring, the moments the payment is due. A cron worker runs it at its next wake.
        self.env.ref("payment_bsv.ir_cron_bsv_check").sudo()._trigger(
            at=lifecycle.expiry_checks(expires_at) + [monitoring_ends_at])
        # The redirect to the payment page. The routes take the transaction id,
        # because invoice references contain "/".
        return {
            "api_url": "/payment/bsv/pay/%s" % tx.id,
            "access_token": payment_utils.generate_access_token(
                tx.reference, tx.id, env=self.env),
        }

    def _bsv_new_address(self, key):
        """Reserve the next address index of the key that has no payment record and no history.

        Returns `(index, address)`. The addresses ahead are read 20 per history call. An address
        that a payment record holds, or whose history shows it used, is passed over and its
        index stays spent. An address that no service could answer for is handed out. Of the
        money already sent to it, only an output in a block below the agreed height at the
        hand-out is never counted: an unconfirmed output, or one in the block at that height or
        above, is counted.
        """
        self.ensure_one()
        window = None
        for _attempt in range(MAX_ATTEMPTS):
            index = self._bsv_reserve_index(key)
            address = key._bsv_address(index)
            if window is None or (address not in window.own and address not in window.read):
                window = self._bsv_look_ahead(key, index)
            if address in window.own or window.answers.get(address):
                continue
            return index, address
        _logger.error(NO_ADDRESS_LOG, self.reference)
        raise ValidationError("Bitcoin SV: " + self.env._(NOT_CREATED))

    def _bsv_look_ahead(self, key, index):
        """The addresses of the key from `index` on, read ahead for the address check.

        `own` holds those a payment record already holds. The others are asked about in one
        reading: `answers` maps an address to whether it was used, and `read` holds the addresses
        asked about up to the first one with no history (one missing from `answers` had no answer).
        """
        addresses = [key._bsv_address(i) for i in range(index, min(index + LOOK_AHEAD, MAX_INDEX))]
        own = set(self.env["payment.bsv.invoice"].sudo().search(
            [("address", "in", addresses)]).mapped("address"))
        ask = [address for address in addresses if address not in own]
        answers = self._bsv_address_history(key.network, ask) if ask else {}
        read = set()
        for address in ask:
            read.add(address)
            if answers.get(address) is False:
                break
        return SimpleNamespace(own=own, read=read, answers=answers)

    @api.model
    def _bsv_reserve_index(self, key):
        """Take the next index of a key on a separate cursor and commit at once.

        A second hand-out that updates the same row while the first is uncommitted gets a
        serialization error, so the statement is tried again after a short random wait.
        """
        for attempt in range(1, INDEX_TRIES + 1):
            try:
                with self.env.registry.cursor() as cr:
                    cr.execute(
                        "UPDATE payment_bsv_key SET next_index = next_index + 1 "
                        "WHERE id = %s RETURNING next_index - 1", (key.id,))
                    index = cr.fetchone()[0]
            except psycopg2.errors.SerializationFailure:
                if attempt == INDEX_TRIES:
                    raise
                time.sleep(random.uniform(0, 0.2 * attempt))
            else:
                key.invalidate_recordset(["next_index"])
                return index

    def _bsv_address_history(self, network, addresses):
        """Whether addresses have transaction history: `{address: bool}`.

        The services are asked in order, 20 addresses per call (Bitails one at a time). An
        address one service cannot answer for, or answers in a way that is not understood, goes
        to the next one; an address no service can answer for is missing from the result. Only
        the addresses up to the first one with no history are needed, so the reading stops there.
        """
        service_model = self.env["payment.bsv.service"].sudo()
        result = {}
        for family in ADDRESS_CHECK_ORDER[network]:
            needed = _still_needed(addresses, result)
            if not needed:
                break
            service = service_model._service_for(network, family)
            if not service:
                continue
            size = 1 if family == "bitails" else MAX_ADDRESSES
            for start in range(0, len(needed), size):
                batch = needed[start:start + size]
                answers = service._address_used(batch)
                # No answer at all: the rest goes to the next service.
                if not answers:
                    _logger.info("Bitcoin SV address check: %s gave no answer that can be used.",
                                 service.name)
                    break
                for address in batch:
                    if address in answers and address not in result:
                        result[address] = answers[address]
                # An address with no history ends the reading: it is the one handed out.
                if any(answers.get(address) is False for address in batch):
                    break
        return result

    # === CHANNELS === #

    def _bsv_pos_order_closed(self):
        """Whether the point of sale order of this transaction is posted or invoiced.

        Such an order cannot take a payment, so a Bitcoin SV payment for it is held.
        """
        self.ensure_one()
        pos_order = self._bsv_documents()[2]
        return bool(pos_order and (pos_order.state == "done" or pos_order.account_move))

    def _bsv_invoice(self):
        """The Bitcoin SV payment record of this transaction (empty for a refund)."""
        self.ensure_one()
        return self.env["payment.bsv.invoice"].sudo().search([("transaction_id", "=", self.id)], limit=1)

    def _extract_amount_data(self, payment_data):
        """Override of `payment`: the module checks the money itself, so Odoo's check matches."""
        if self.provider_code != "bsv":
            return super()._extract_amount_data(payment_data)
        if self.operation == "refund":
            return {"amount": abs(self.amount), "currency_code": self.currency_id.name}
        invoice = self._bsv_invoice()
        if not invoice:
            return super()._extract_amount_data(payment_data)
        return {"amount": invoice.fiat_amount, "currency_code": invoice.currency_id.name}

    def _apply_updates(self, payment_data):
        """Override of `payment`: move the transaction to the state the payment record wants.

        The payload is only a wake-up call. The target is read fresh from the database.
        """
        if self.provider_code != "bsv":
            return super()._apply_updates(payment_data)
        if self.operation == "refund":
            return self._bsv_apply_refund_state()
        invoice = self._bsv_invoice()
        if not invoice:
            return
        invoice.invalidate_recordset()
        try:
            target = invoice.odoo_target
            message = invoice._bsv_state_message()
            reference = invoice._bsv_completing_txid()
            if reference and target in ("pending", "done") and self.provider_reference != reference:
                self.provider_reference = reference
            if target == "pending":
                if self.state == "pending":
                    # Odoo skips a transaction that is pending already: write the message.
                    if self.state_message != message:
                        self.with_context(payment_safe_write=True).write({"state_message": message})
                else:
                    self._set_pending(state_message=message, extra_allowed_states=("cancel",))
            elif target == "done":
                self._set_done(state_message=message, extra_allowed_states=("cancel",))
            elif target == "cancel":
                if self.state == "cancel":
                    if self.state_message != message:
                        self.with_context(payment_safe_write=True).write({"state_message": message})
                else:
                    self._set_canceled(state_message=message)
            elif target == "error":
                self._set_error(message, extra_allowed_states=("cancel",))
        except Exception:
            _logger.exception("Could not apply the state of Bitcoin SV payment %s.", self.reference)
            raise

    def _bsv_apply_refund_state(self):
        """A refund transaction follows its claim.

        It stays pending until the claim is completed and is canceled with the claim. While it is
        pending, each step is written straight on the transaction as its state message, because
        `_set_pending` skips a transaction that is pending already.
        """
        claim = self.env["payment.bsv.refund"].sudo().search([("transaction_id", "=", self.id)], limit=1)
        if not claim:
            return
        claim.invalidate_recordset()
        message = claim._bsv_transaction_message()
        if claim.state == "done":
            self._set_done(state_message=message)
        elif claim.state == "cancelled":
            self._set_canceled(state_message=message)
        elif self.state == "pending":
            self.with_context(payment_safe_write=True).write({"state_message": message})
        else:
            self._set_pending(state_message=message)

    # === MERCHANT DECISIONS === #

    def action_confirm(self):
        """Override of `payment`: Odoo's "Mark as Confirmed" works as in core.

        Afterwards the Bitcoin SV payment shows Settled (Marked), without a dialog or an alert.
        """
        super().action_confirm()
        for tx in self.filtered(lambda t: t.provider_code == "bsv" and t.state == "done"):
            invoice = tx._bsv_invoice()
            if invoice:
                invoice._bsv_mark_settled_by_odoo()
