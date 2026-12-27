"""Refund claims: the model, the amounts of each option and the claim lifecycle."""

import logging
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from types import SimpleNamespace

import psycopg2.errors

from odoo import SUPERUSER_ID, api, fields, models
from odoo.addons.payment import utils as payment_utils
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.translate import LazyTranslate

from ..bsv_core import amounts as core_amounts
from ..bsv_core import bip21
from ..bsv_core import tx as core_tx
from ..bsv_core.address import parse_address, script_for_address
from ..bsv_core.errors import CoreError, TooLarge
from ..bsv_core.util import is_hex
from .payment_bsv_rate import RATE_SOURCES

_lt = LazyTranslate(__name__)
_logger = logging.getLogger(__name__)

_SATS_MESSAGE = "Satoshi amounts are whole numbers and never negative."
# A payment in these statuses can still change by itself, so only the overpaid part is refunded.
RUNNING_STATUSES = ("new", "processing")
OPEN_STATES = ("waiting_address", "address_received", "approved", "sent")
CONCURRENCY_ERRORS = (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable)
# Addresses read in one history call.
ADDRESS_BATCH = 20

ACTIVE_TEXT = _lt("Refund in process")
PERCENT_TEXT = _lt("Percentage must be a numeric value between 0 and 100")
NO_PAYMENTS_TEXT = _lt("There are no settled payments to refund")
OVERPAID_TEXT = _lt("The overpaid amount has not settled yet")
AMOUNT_TEXT = _lt("Amount must be greater than 0")
CURRENCY_TEXT = _lt("Invalid currency")
NO_RATE_TEXT = _lt("Impossible to fetch rate: %s")
ZERO_TEXT = _lt("Refund amount must be greater than 0")
BSV_DECIMALS_TEXT = _lt("A Bitcoin SV amount has at most 8 decimals.")
NOT_AVAILABLE_TEXT = _lt("This action isn't available for this document.")
# The message after "Mark as awaiting payment".
AWAITING_DONE_TEXT = _lt("Payout payments have been marked as awaiting payment")
PREFIX = "Bitcoin SV: "
# The state messages of a refund transaction, shown after the "Bitcoin SV: " prefix.
CREATED_TEXT = _lt(
    "Refund successfully created! The customer needs to enter their address and claim the refund.")
# The notification for a payout paid from an outside wallet.
EXTERNAL_TEXT = _lt(
    "A payment that was made to an approved payout by an external wallet is waiting for "
    "your confirmation.")

CLAIM_TEXTS = {
    "claim_title": _lt("Refund %s"),
    "claim_amount": _lt("Available claim"),
    "claim_address_label": _lt("Enter destination to claim funds"),
    "claim_submit": _lt("Claim Funds"),
    "claim_claims": _lt("Claims"),
    "claim_none": _lt("No claim made yet."),
    "claim_destination": _lt("Destination"),
    "claim_method": _lt("Method"),
    "claim_requested": _lt("Amount requested"),
    "claim_status": _lt("Status"),
    "claim_bad_address": _lt("A valid address was not provided"),
    "claim_submitted_approval": _lt(
        "Your claim request of %(amount)s to %(address)s has been submitted and is awaiting "
        "approval"),
    "claim_submitted_payment": _lt(
        "Your claim request of %(amount)s to %(address)s has been submitted and is awaiting "
        "payment"),
}
CLAIM_TITLE = CLAIM_TEXTS["claim_title"]
CLAIM_BAD_ADDRESS = CLAIM_TEXTS["claim_bad_address"]
# The text for a destination another open payout already uses.
DUPLICATE_ADDRESS_TEXT = _lt("This address is already used for another payout")
# Two claims entered at the same moment take this lock one after the other.
ADDRESS_LOCK = 7355608
CANCEL_STATES = ("waiting_address", "address_received", "approved")


def _dec(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _round(value, places):
    """Round half to even to `places` decimals."""
    return Decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def _text(value):
    return format(value, "f")


class PaymentBsvRefund(models.Model):
    _name = "payment.bsv.refund"
    _description = "Refund"
    _inherit = ["mail.thread"]
    _order = "id desc"

    _open_claim_unique = models.UniqueIndex(
        "(invoice_id) WHERE state NOT IN ('done', 'cancelled')",
        "Refund in process",
    )
    _sats_due_whole = models.Constraint(
        "CHECK (sats_due >= 0 AND sats_due = trunc(sats_due))", _SATS_MESSAGE,
    )

    name = fields.Char(string="Reference", copy=False, readonly=True)
    invoice_id = fields.Many2one(
        "payment.bsv.invoice", string="Payment", required=True, ondelete="restrict",
        readonly=True,
    )
    company_id = fields.Many2one(related="invoice_id.company_id", store=True)
    currency_id = fields.Many2one(related="invoice_id.currency_id", store=True)
    transaction_id = fields.Many2one("payment.transaction", string="Refund transaction", readonly=True)
    kind = fields.Selection([("booked", "Booked"), ("unbooked", "Unbooked")], required=True, readonly=True)
    option = fields.Selection(
        [
            ("overpaid", "Overpaid amount"),
            ("rate_then", "The crypto currency price, at the rate the invoice got paid."),
            ("current_rate", "The crypto currency price, at the current rate."),
            ("fiat", "The invoice currency, at the rate when the refund will be sent."),
            ("custom", "Custom amount"),
        ],
        required=True,
        readonly=True,
    )
    custom_amount = fields.Char(string="Custom amount", readonly=True)
    custom_currency = fields.Char(string="Custom currency", readonly=True)
    custom_entered = fields.Char(string="Custom amount before the deduction", readonly=True)
    deduction = fields.Float(string="Deduction (%)", digits=(5, 2), default=0, readonly=True)
    fiat_amount = fields.Monetary(string="Total Fiat", currency_field="currency_id", readonly=True)
    state = fields.Selection(
        [
            ("waiting_address", "No claim made yet"),
            ("address_received", "Awaiting Approval"),
            ("approved", "Awaiting Payment"),
            ("sent", "In Progress"),
            ("done", "Completed"),
            ("cancelled", "Cancelled"),
        ],
        default="waiting_address",
        tracking=True,
        required=True,
        readonly=True,
    )
    access_token = fields.Char(copy=False, readonly=True)
    refund_address = fields.Char(string="Destination", readonly=True)
    sats_due = fields.Float(string="Satoshis due", digits=(16, 0), readonly=True)
    overpaid_sats = fields.Float(
        string="Overpaid before the deduction (sats)", digits=(16, 0), readonly=True,
        help="The overpaid amount this claim was created for, before the deduction.")
    covered_sats = fields.Float(
        string="Covered (sats)", digits=(16, 0), readonly=True,
        help="The received satoshis this refund covers. A refund that Odoo does not book counts "
             "them before any deduction, a booked one by its own amount after the deduction.")
    rate = fields.Char(readonly=True)
    rate_source = fields.Selection(RATE_SOURCES, readonly=True)
    rate_time = fields.Datetime(readonly=True)
    approved_height = fields.Integer(readonly=True)
    txid = fields.Char(string="Transaction", size=64, readonly=True)
    paid_output_ids = fields.One2many("payment.bsv.refund.output", "claim_id", string="Paid outputs", readonly=True)
    checked_at = fields.Datetime(readonly=True)
    done_at = fields.Datetime(string="Paid on", readonly=True)
    claim_url = fields.Char(string="Share Link", compute="_compute_claim_url")
    amount_text = fields.Char(string="Claim amount", compute="_compute_amount_text")
    amount_admin = fields.Char(string="Amount", compute="_compute_amount_text")
    external_text = fields.Char(string="Status", compute="_compute_external_text")

    @api.constrains("deduction")
    def _check_deduction(self):
        for claim in self:
            if not 0 <= claim.deduction <= 100:
                raise ValidationError(self.env._(PERCENT_TEXT))

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError(self.env._(
                "You are not allowed to create '%(document_kind)s' (%(document_model)s) records.",
                document_kind=self.env["ir.model"].sudo()._get(self._name).name,
                document_model=self._name))
        sequence = self.env["ir.sequence"]
        for vals in vals_list:
            if not vals.get("name"):
                vals["name"] = sequence.next_by_code("payment_bsv.refund") or "BSVR-00000"
            if vals.get("option") == "custom" and not vals.get("custom_currency"):
                invoice = self.env["payment.bsv.invoice"].browse(vals.get("invoice_id"))
                vals["custom_currency"] = invoice.currency_id.name
        claims = super().create(vals_list)
        for claim in claims:
            claim.access_token = payment_utils.generate_access_token(
                claim.name, claim.id, env=self.env,
            )
        return claims

    def write(self, vals):
        """Only the module itself (superuser) changes the stored claim data."""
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

    # === COMPUTES === #

    def _compute_claim_url(self):
        for claim in self:
            if not claim.id:
                claim.claim_url = False
                continue
            tx = claim.invoice_id.sudo().transaction_id
            claim.claim_url = "%s/payment/bsv/refund/%s?access_token=%s" % (
                tx.get_base_url(), claim.id, claim.access_token)

    @api.depends("state", "txid")
    def _compute_external_text(self):
        """The notification text, shown with "Mark as already paid"."""
        for claim in self:
            claim.external_text = (
                self.env._(EXTERNAL_TEXT) if claim.state == "approved" and claim.txid else False)

    @api.depends("sats_due", "option", "fiat_amount", "custom_amount", "custom_currency")
    def _compute_amount_text(self):
        """The claim amount as the customer sees it: BSV, or the claim's currency.

        The merchant's list shows BSV once the amount is fixed in satoshis.
        """
        for claim in self:
            if claim.option == "fiat":
                claim.amount_text = "%s %s" % (
                    _text(_round(Decimal(str(claim.fiat_amount)), claim.currency_id.decimal_places)),
                    claim.currency_id.name)
            elif claim.option == "custom" and claim.custom_currency != "BSV":
                claim.amount_text = "%s %s" % (claim.custom_amount, claim.custom_currency)
            else:
                claim.amount_text = "%s BSV" % bip21.format_amount(int(claim.sats_due))
            claim.amount_admin = (
                "%s BSV" % bip21.format_amount(int(claim.sats_due))
                if claim.sats_due else claim.amount_text)

    # === AMOUNTS === #

    @api.model
    def _bsv_basis(self, invoice):
        """`(paid_basis, paid_value)`: satoshis still to refund from and their value in the order currency.

        What done claims already returned is taken off, so a claim never asks for more than is left.
        The price is the basis only for a payment marked settled that received nothing at all:
        money received and not settled yet gives nothing to refund.
        """
        settled = int(invoice.settled_sats or 0)
        if settled > 0:
            basis = max(0, settled - int(invoice.refunded_sats or 0))
        elif (invoice.status == "settled" and invoice.exception == "marked"
              and not int(invoice.received_sats or 0)):
            basis = int(invoice.expected_sats or 0)
        else:
            basis = 0
        rate = _dec(invoice.rate) if invoice.rate else None
        if not basis or not rate or rate <= 0:
            return basis, Decimal(0)
        return basis, core_amounts.fiat_value(basis, rate, invoice.currency_id.decimal_places)

    @api.model
    def _bsv_overpaid(self, invoice):
        """The overpaid satoshis not yet returned: what was received above what was expected,
        less the overpayment that done `overpaid` claims were created for."""
        returned = sum(
            int(claim.overpaid_sats or 0) for claim in invoice.refund_ids
            if claim.state == "done" and claim.option == "overpaid")
        settled = int(invoice.settled_sats or 0)
        left = settled - int(invoice.refunded_sats or 0)
        return max(0, min(settled - int(invoice.expected_sats or 0) - returned, left))

    @api.model
    def _bsv_extra_after_settled(self, invoice):
        """Satoshis received above the price on a payment that settled with no exception, whose
        Odoo transaction is done, and that no finished unbooked claim returned yet.

        The money that arrived after Settled is added to Received and the exception stays
        `none`. It is returned with the Custom amount option. Never more than is left to refund.
        """
        if not (invoice.status == "settled" and invoice.exception == "none"
                and invoice.transaction_id.state == "done"):
            return 0
        returned = sum(
            int(claim.covered_sats or claim.sats_due or 0) for claim in invoice.refund_ids
            if claim.state == "done" and claim.kind == "unbooked")
        settled = int(invoice.settled_sats or 0)
        left = settled - int(invoice.refunded_sats or 0)
        extra = settled - int(invoice.expected_sats or 0) - returned
        return max(0, min(extra, left))

    @api.model
    def _bsv_custom_basis(self, invoice):
        """`(basis, value)` a custom amount is measured against: only the extra money after Settled
        when that is what the payment offers, else everything still to refund."""
        extra = self._bsv_extra_after_settled(invoice)
        rate = _dec(invoice.rate) if invoice.rate else None
        if not extra:
            return self._bsv_basis(invoice)
        if not rate or rate <= 0:
            return extra, Decimal(0)
        return extra, core_amounts.fiat_value(extra, rate, invoice.currency_id.decimal_places)

    @api.model
    def _bsv_covered(self, invoice, basis, amount, paid_value):
        """The received satoshis a refund of `amount` (order currency) covers.

        An amount that reaches the value paid covers all of `basis`; a smaller one covers its
        worth at the invoice rate.
        """
        if amount >= paid_value:
            return basis
        return min(basis, core_amounts.sats_at_current_rate(amount, _dec(invoice.rate)))

    @api.model
    def _bsv_has_overpaid_part(self, invoice):
        """Whether money above the order was received that Odoo never booked.

        That is a Paid over payment, and a payment marked settled after more than the order
        arrived: Odoo books only the order amount, so the rest goes back unbooked.
        """
        return invoice.exception == "paid_over" or (
            invoice.status == "settled" and invoice.exception == "marked"
            and int(invoice.settled_sats or 0) > int(invoice.expected_sats or 0))

    @api.model
    def _bsv_percent(self, deduction):
        percent = _dec(deduction if deduction not in (None, False) else 0)
        if percent is None or not percent.is_finite() or not 0 <= percent <= 100:
            raise UserError(self.env._(PERCENT_TEXT))
        return percent

    @api.model
    def _bsv_current_rate(self, invoice, code):
        """`(rate, source, time)` for a currency now, or an error that names the rule."""
        rate, source, fetched = self.env["payment.bsv.rate"].get_rate_info(
            invoice.provider_id, code, key_set=bool(invoice.key_id))
        if rate is None:
            raise UserError(self.env._(NO_RATE_TEXT) % ("BSV_%s" % code))
        return rate, source, fetched

    @api.model
    def _bsv_options(self, invoice):
        """The options a refund of this payment offers, as `[(key, amount_label, text)]`.

        A payment that is still New or Processing offers nothing. A payment with money above
        the order offers `overpaid`, and a done transaction only that one.
        `rate_then`, `current_rate` and `fiat` are left out when their amount is 0.
        """
        invoice = invoice.sudo()
        options = []
        if invoice.status in RUNNING_STATUSES:
            return options
        if self._bsv_has_overpaid_part(invoice):
            options.append((
                "overpaid", self.env._("%s BSV", bip21.format_amount(self._bsv_overpaid(invoice))),
                self.env._("The crypto currency amount that was overpaid.")))
        if invoice.transaction_id.state == "done":
            if self._bsv_extra_after_settled(invoice) > 0:
                options.append(self._bsv_custom_option())
            return options
        basis, value = self._bsv_basis(invoice)
        if basis:
            options.append((
                "rate_then", self.env._("%s BSV", bip21.format_amount(basis)),
                self.env._("The crypto currency price, at the rate the invoice got paid.")))
        if value > 0:
            try:
                rate = self._bsv_current_rate(invoice, invoice.currency_id.name)[0]
                sats = core_amounts.sats_at_current_rate(value, rate)
            except UserError:
                sats = 0
            if sats:
                options.append((
                    "current_rate", self.env._("%s BSV", bip21.format_amount(sats)),
                    self.env._("The crypto currency price, at the current rate.")))
            options.append((
                "fiat", "%s %s" % (_text(value), invoice.currency_id.name),
                self.env._("The invoice currency, at the rate when the refund will be sent.")))
        options.append(self._bsv_custom_option())
        return options

    @api.model
    def _bsv_custom_option(self):
        return (
            "custom", self.env._("Custom amount"),
            self.env._("The specified amount with the specified currency, at the rate when the "
                       "refund will be sent."))

    @api.model
    def _bsv_create_claim(self, invoice, kind, option, deduction=0, custom_amount=None,
                          custom_currency=None, odoo_amount=None, before_amount=None,
                          transaction=None):
        """Create a refund claim for a payment, with its amounts. Raises `UserError`.

        `odoo_amount` and `before_amount` are the booked amount (the deduction applied) and the
        amount before it, for a booked claim.
        """
        invoice = invoice.sudo().with_company(invoice.company_id)
        self = self.sudo().with_company(invoice.company_id)
        if invoice.refund_ids.filtered(lambda c: c.state in OPEN_STATES):
            raise UserError(self.env._(ACTIVE_TEXT))
        if kind == "unbooked" and invoice.status in RUNNING_STATUSES:
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        percent = self._bsv_percent(deduction)
        booked = kind == "booked"
        basis, paid_value = (
            self._bsv_custom_basis(invoice) if option == "custom" and not booked
            else self._bsv_basis(invoice))
        currency = invoice.currency_id
        decimals = currency.decimal_places
        values = {
            "invoice_id": invoice.id, "kind": kind, "option": option,
            "deduction": float(percent), "transaction_id": transaction.id if transaction else False,
        }
        invoice_rate = {
            "rate": invoice.rate, "rate_source": invoice.rate_source, "rate_time": invoice.rate_time}
        carried = None
        if booked:
            before = _dec(before_amount if before_amount is not None else odoo_amount)
            carried = _dec(odoo_amount)
            if option == "overpaid" or before is None or carried is None:
                raise UserError(self.env._(NOT_AVAILABLE_TEXT))
            fiat_basis = min(before, paid_value)
        else:
            fiat_basis = paid_value
        sats = None
        if option == "overpaid":
            over = self._bsv_overpaid(invoice)
            if not self._bsv_has_overpaid_part(invoice) or over <= 0:
                raise UserError(self.env._(OVERPAID_TEXT))
            sats = core_amounts.apply_deduction(over, percent)
            values.update(sats_due=sats, overpaid_sats=over, covered_sats=over, **invoice_rate)
            if invoice.rate:
                values["fiat_amount"] = float(
                    core_amounts.fiat_value(over, _dec(invoice.rate), decimals))
        elif option in ("rate_then", "current_rate", "fiat"):
            if not basis:
                raise UserError(self.env._(NO_PAYMENTS_TEXT))
            if booked and fiat_basis < paid_value:
                basis = min(basis, core_amounts.sats_at_current_rate(
                    fiat_basis, _dec(invoice.rate)))
            # These options return the whole value paid, so they cover all of it, whatever
            # the rate or the deduction makes the customer receive. A booked claim covers its
            # own amount after the deduction (at most what Odoo books), because Odoo still offers the rest.
            values["covered_sats"] = basis
            if booked:
                values["covered_sats"] = self._bsv_covered(invoice, basis, min(
                    carried, _round(fiat_basis * (100 - percent) / 100, decimals)), paid_value)
            if option == "rate_then":
                sats = core_amounts.apply_deduction(basis, percent)
                values.update(sats_due=sats, fiat_amount=float(fiat_basis), **invoice_rate)
            elif option == "current_rate":
                rate, source, fetched = self._bsv_current_rate(invoice, currency.name)
                sats = core_amounts.apply_deduction(
                    core_amounts.sats_at_current_rate(fiat_basis, rate), percent)
                values.update(
                    sats_due=sats, fiat_amount=float(fiat_basis), rate=str(rate),
                    rate_source=source, rate_time=fetched)
            else:
                amount = _round(fiat_basis * (100 - percent) / 100, decimals)
                if booked:
                    amount = min(carried, amount)
                if amount <= 0:
                    raise UserError(self.env._(ZERO_TEXT))
                values.update(sats_due=0, fiat_amount=float(amount))
        elif option == "custom":
            sats = self._bsv_custom_values(
                invoice, values, booked, percent, custom_amount, custom_currency, carried,
                fiat_basis, basis, paid_value)
        else:
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        if sats is not None and sats <= 0:
            raise UserError(self.env._(ZERO_TEXT))
        return self.create(values)

    @api.model
    def _bsv_custom_values(self, invoice, values, booked, percent, custom_amount, custom_currency,
                           carried, fiat_basis, basis, paid_value):
        """Check and store a custom amount. Returns the satoshis when they are fixed now.

        Also stores the received satoshis it covers, when the invoice rate can tell.
        """
        currency = invoice.currency_id
        if booked:
            code = currency.name
            amount = min(carried, _round(
                fiat_basis * (100 - percent) / 100, currency.decimal_places))
        else:
            code = (custom_currency or currency.name).strip().upper()
            amount = _dec(custom_amount) if custom_amount not in (None, False, "") else None
            if amount is None or not amount.is_finite() or amount <= 0:
                raise UserError(self.env._(AMOUNT_TEXT))
            if code != "BSV" and not self.env["res.currency"].search_count(
                    [("name", "=", code), ("active", "=", True)]):
                raise UserError(self.env._(CURRENCY_TEXT))
        if code == "BSV":
            sats = core_amounts.bsv_to_sats(amount)
            if sats is None:
                raise UserError(self.env._(BSV_DECIMALS_TEXT))
            values["covered_sats"] = min(basis, sats)
            sats = core_amounts.apply_deduction(sats, percent)
            values.update(
                custom_amount=bip21.format_amount(max(sats, 0)), custom_currency="BSV",
                sats_due=sats)
            return sats
        if booked:
            amount = _round(amount, currency.decimal_places)
        else:
            self._bsv_current_rate(invoice, code)
            if code == currency.name and invoice.rate and _dec(invoice.rate):
                values["covered_sats"] = self._bsv_covered(invoice, basis, amount, paid_value)
            elif code != currency.name:
                values["custom_entered"] = _text(amount)
            amount = _round(amount * (100 - percent) / 100, 8)
        if amount <= 0:
            raise UserError(self.env._(ZERO_TEXT))
        values.update(custom_amount=_text(amount), custom_currency=code, sats_due=0)
        if code == currency.name:
            values["fiat_amount"] = float(amount)
            if booked and invoice.rate and _dec(invoice.rate):
                values["covered_sats"] = self._bsv_covered(invoice, basis, amount, paid_value)
        return None

    # === STATE CHANGES === #

    def _bsv_require_billing(self):
        self.invoice_id._bsv_require_billing()

    def _bsv_chain(self):
        return self.env["payment.bsv.chain"].sudo().search(
            [("network", "=", self.invoice_id.network)], limit=1)

    def _bsv_commit(self, values, outputs=(), direct=False, expected=None):
        """Write a change of the claim and, for a booked claim, tell the refund transaction.

        With `direct` the caller's cursor does everything (the scheduled check, which commits
        itself). Otherwise a booked claim is written on a new cursor, because Odoo's processing
        job runs on its own cursor and cannot see uncommitted payment data;
        the processing then runs on the caller's cursor.
        """
        self.ensure_one()
        tx = self.transaction_id.sudo()
        changes_state = any(
            name in values and values[name] != self[name] for name in ("state", "txid"))
        if direct or not tx:
            claim = self.sudo()
            if expected and claim.state not in expected:
                raise UserError(self.env._(NOT_AVAILABLE_TEXT))
            claim.write(values)
            for output in outputs:
                self.env["payment.bsv.refund.output"].sudo().create(dict(output, claim_id=claim.id))
            if tx and changes_state:
                tx._record({"reference": tx.reference, "bsv_claim": self.id})
            return
        context = {key: value for key, value in self.env.context.items() if key in ("lang", "tz")}
        context["allowed_company_ids"] = [tx.company_id.id]
        with self.env.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, context)
            cr.execute("SELECT state FROM payment_bsv_refund WHERE id = %s FOR UPDATE", (self.id,))
            current = cr.fetchone()[0]
            if expected and current not in expected:
                raise UserError(self.env._(NOT_AVAILABLE_TEXT))
            claim = env["payment.bsv.refund"].browse(self.id)
            claim.write(values)
            for output in outputs:
                env["payment.bsv.refund.output"].create(dict(output, claim_id=claim.id))
            if changes_state:
                claim.transaction_id._record({"reference": tx.reference, "bsv_claim": self.id})
        self.env.invalidate_all()
        if changes_state:
            self.env["payment.transaction"].sudo()._run_processing()

    def _bsv_transaction_message(self):
        """The state message of the refund transaction for the step of this claim.

        Each text starts with the prefix "Bitcoin SV: ". A step without its own text shows the
        name of the step.
        """
        self.ensure_one()
        env = self.env
        if self.state == "waiting_address":
            text = env._(CREATED_TEXT)
        elif self.state == "approved" and self.txid:
            text = env._(EXTERNAL_TEXT)
        else:
            text = dict(self._fields["state"]._description_selection(env))[self.state]
        return PREFIX + text

    def _bsv_submit_address(self, address):
        """The customer enters a refund address on the claim page (after the token check)."""
        self.ensure_one()
        claim = self.sudo()
        if claim.state != "waiting_address":
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        address = (address or "").strip()
        try:
            parse_address(address, claim.invoice_id.network)
        except CoreError:
            raise UserError(self.env._(CLAIM_BAD_ADDRESS))
        if claim._bsv_address_taken(address):
            raise UserError(self.env._(DUPLICATE_ADDRESS_TEXT))
        values = {"refund_address": address, "state": "address_received"}
        if claim._bsv_auto_approves():
            # The amount is in BSV and fixed already: no rate is chosen at approval.
            chain = claim._bsv_chain()
            if chain and chain.agreed_height:
                values.update(state="approved", approved_height=chain.agreed_height)
        claim._bsv_commit(values, expected=("waiting_address",))
        return True

    def _bsv_address_taken(self, address):
        """Whether another claim that is not done or cancelled already uses the address.

        A destination has at most one active payout, so one payment never feeds two
        claims. The lock makes two claims entered at the same moment wait for each other, and
        the count is read on a new cursor, which sees what the other claim has committed.
        """
        self.ensure_one()
        self.env.cr.execute("SELECT pg_advisory_xact_lock(%s)", (ADDRESS_LOCK,))
        with self.env.registry.cursor() as cr:
            cr.execute(
                "SELECT 1 FROM payment_bsv_refund WHERE id != %s AND refund_address = %s "
                "AND state NOT IN ('done', 'cancelled') LIMIT 1", (self.id, address))
            return bool(cr.fetchone())

    def _bsv_auto_approves(self):
        """Whether the claim is approved as soon as the customer's address is in.

        An unbooked claim whose amount is in BSV is. The merchant who creates it is the one
        who approves it. `fiat`, a custom amount in another currency and every booked claim
        wait for "Approve", which fixes their rate.
        """
        self.ensure_one()
        return self.kind == "unbooked" and (
            self.option in ("overpaid", "rate_then", "current_rate")
            or (self.option == "custom" and self.custom_currency == "BSV"))

    def action_approve(self):
        """Approve the claim: fix the amount in satoshis and the height the refund must follow."""
        self.ensure_one()
        self._bsv_require_billing()
        claim = self.sudo()
        if claim.state != "address_received":
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        chain = claim._bsv_chain()
        # Without a chain height the first check sets it. Nothing is matched before.
        values = {"state": "approved", "approved_height": chain.agreed_height if chain else 0}
        invoice = claim.invoice_id
        if claim.option == "fiat":
            rate, source, fetched = claim._bsv_current_rate(invoice, invoice.currency_id.name)
            values.update(
                sats_due=core_amounts.sats_for(Decimal(str(claim.fiat_amount)), rate),
                rate=str(rate), rate_source=source, rate_time=fetched)
        elif claim.option == "custom" and claim.custom_currency != "BSV":
            rate, source, fetched = claim._bsv_current_rate(invoice, claim.custom_currency)
            values.update(
                sats_due=core_amounts.sats_for(Decimal(claim.custom_amount), rate),
                rate=str(rate), rate_source=source, rate_time=fetched)
            if not claim.covered_sats:
                values["covered_sats"] = values["sats_due"]
                if claim.custom_entered:
                    # The amount the merchant entered, before the deduction, at this rate.
                    values["covered_sats"] = min(
                        claim._bsv_custom_basis(invoice)[0],
                        core_amounts.sats_for(Decimal(claim.custom_entered), rate))
        claim._bsv_commit(values, expected=("address_received",))
        return True

    def action_cancel_claim(self):
        self.ensure_one()
        self._bsv_require_billing()
        claim = self.sudo()
        # A refund that is In Progress or Completed cannot be cancelled.
        if claim.state not in CANCEL_STATES:
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        claim._bsv_commit({"state": "cancelled"}, expected=CANCEL_STATES)
        return True

    def action_mark_paid(self):
        """"Mark as already paid": the payment the check found came from an outside wallet.

        It is offered on every refund that awaits payment. When the check found a
        transaction, the claim moves to In Progress and completes after 1 confirmation. When it
        found none, the claim is Completed at once.
        """
        self.ensure_one()
        self._bsv_require_billing()
        claim = self.sudo()
        if claim.state != "approved":
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        if claim.txid:
            claim._bsv_commit({"state": "sent"}, expected=("approved",))
            return True
        claim._bsv_commit(
            {"state": "done", "done_at": fields.Datetime.now()}, expected=("approved",))
        claim.invoice_id.sudo()._bsv_end_returned_payment()
        return True

    def action_mark_awaiting_payment(self):
        """"Mark as awaiting payment": an In Progress refund goes back to Awaiting Payment.

        The stored transaction is dropped. The check then looks for
        the payment again, so a replacement of a transaction that vanished is found.
        """
        self.ensure_one()
        self._bsv_require_billing()
        claim = self.sudo()
        if claim.state != "sent":
            raise UserError(self.env._(NOT_AVAILABLE_TEXT))
        claim._bsv_commit({"state": "approved", "txid": False, "checked_at": False}, expected=("sent",))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "message": self.env._(AWAITING_DONE_TEXT),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    # === CHECK OF AN APPROVED OR SENT REFUND === #

    def _bsv_listing(self, answers):
        """The transactions the families list for the refund address: `{txid: {family: height}}`."""
        seen = {}
        for family, entries in answers.items():
            entry = (entries or {}).get(self.refund_address)
            if not entry or not entry.get("answered"):
                continue
            for item in entry["confirmed"]:
                seen.setdefault(item["txid"], {})[family] = item["height"]
            if entry["unconfirmed_reliable"]:
                for txid in entry["unconfirmed"]:
                    seen.setdefault(txid, {}).setdefault(family, None)
        return SimpleNamespace(seen=seen, status_cache={})

    def _bsv_ready_chain(self):
        """The chain row when the header store can tell a height, else None."""
        chain = self._bsv_chain()
        if not chain or not chain.synced or not chain.agreed_height or chain.floor_tripped:
            return None
        return chain

    def _bsv_read(self, txid, listing):
        """What a listed transaction pays this claim: `{"outputs": [...], "internal": bool}`.

        None when two chain families do not list it, it cannot be read, or its outputs to the
        refund address are not exactly the amount due. No write.
        """
        self.ensure_one()
        invoice = self.invoice_id.sudo()
        network = invoice.network
        families = set(listing.seen.get(txid, {}))
        if network == "test" and "bsva" in families and "bitails" not in families:
            if invoice._bsv_bitails_status(listing, txid) in ("mempool", "confirmed"):
                families.add("bitails")
        if len(families) < 2:
            return None
        try:
            raw = self.env["payment.bsv.service"].sudo()._raw_tx(network, txid)
            tx = core_tx.parse_hex(raw) if raw else None
        except (TooLarge, CoreError):
            tx = None
        if tx is None:
            return None
        script = script_for_address(self.refund_address, network)
        used = {
            (row.txid, row.vout) for row in self.env["payment.bsv.refund.output"].sudo().search(
                [("txid", "=", txid)])}
        free = [
            (vout, out.satoshis) for vout, out in enumerate(tx.outputs)
            if out.script == script and (txid, vout) not in used]
        due = int(self.sats_due)
        if due <= 0:
            return None
        # The outputs to the address that no other claim recorded add up exactly to the amount due.
        if sum(sats for _vout, sats in free) != due:
            return None
        match = free
        return {
            "outputs": [{"txid": txid, "vout": vout, "sats": sats} for vout, sats in match],
            "internal": self._bsv_spends_shop_outputs(tx),
        }

    def _bsv_spends_shop_outputs(self, tx):
        """Whether a transaction spends outputs this module recorded for the shop's own payments."""
        previous = {item.prev_txid for item in tx.inputs}
        if not previous:
            return False
        recorded = {
            (row.txid, row.vout) for row in self.env["payment.bsv.output"].sudo().search(
                [("txid", "in", list(previous))])}
        return any((item.prev_txid, item.vout) in recorded for item in tx.inputs)

    def _bsv_history(self, answers=None):
        """The history answers for the refund address: the ones read for every open claim
        together (`answers`), or one call per family for this claim alone."""
        self.ensure_one()
        if answers is None:
            answers = self.env["payment.bsv.service"].sudo()._history(
                self.invoice_id.network, [self.refund_address])
        return answers

    def _bsv_matches(self, answers=None):
        """The transactions that paid an approved claim, as `[(txid, read)]` in listing order.

        They must arrive after the approval: one mined at or before the approved height is no
        refund of this claim. All of them are candidates. No write.
        """
        self.ensure_one()
        listing = self._bsv_listing(self._bsv_history(answers))
        matches = []
        for txid, heights in listing.seen.items():
            if any(height is not None and height <= self.approved_height for height in heights.values()):
                continue
            read = self._bsv_read(txid, listing)
            if read:
                matches.append((txid, read))
        return matches

    def _bsv_evaluate(self, txid, answers=None):
        """Read the chain for a sent refund. No write. Returns `{"done": bool, "outputs": [...]}`.

        The refund is done after 1 confirmation in a block above the approved height.
        """
        self.ensure_one()
        result = {"done": False, "outputs": []}
        chain = self._bsv_ready_chain()
        if not chain:
            return result
        listing = self._bsv_listing(self._bsv_history(answers))
        read = self._bsv_read(txid, listing)
        if not read:
            return result
        proof = chain._prove(txid)
        if not proof or proof["confirmations"] < 1 or proof["block_height"] <= self.approved_height:
            return result
        result.update(done=True, outputs=read["outputs"])
        return result

    def _bsv_apply_result(self, result, txid, direct=False):
        """Store the outcome of a check of a sent refund: the paid outputs and the state `done`."""
        self.ensure_one()
        now = fields.Datetime.now()
        values = {"txid": txid, "checked_at": now}
        if result["done"]:
            values.update(state="done", done_at=now)
        self._bsv_commit(
            values, outputs=result["outputs"] if result["done"] else (), direct=direct,
            expected=("approved", "sent"))
        if result["done"]:
            self.invoice_id.sudo()._bsv_end_returned_payment(direct=direct)

    def _bsv_needs_history(self):
        """Whether the scheduled check of this claim reads the history of its refund address."""
        self.ensure_one()
        if not self.refund_address or not self._bsv_ready_chain():
            return False
        if self.state == "sent":
            return is_hex((self.txid or "").strip().lower(), 64)
        return self.state == "approved" and bool(self.approved_height)

    def _bsv_check(self, answers=None):
        """One scheduled check of an approved or sent claim. Writes on the caller's cursor.

        `answers` are the history answers read for every open claim together.
        """
        self.ensure_one()
        chain = self._bsv_ready_chain()
        if not chain:
            return
        if self.state == "sent":
            txid = (self.txid or "").strip().lower()
            if is_hex(txid, 64):
                self._bsv_apply_result(self._bsv_evaluate(txid, answers), txid, direct=True)
        elif not self.approved_height:
            self._bsv_commit({"approved_height": chain.agreed_height}, direct=True)
        else:
            # Every matching transaction is a candidate while the claim awaits payment, also when
            # one is stored already: a stored one that vanished is replaced by the next match.
            matches = self._bsv_matches(answers)
            internal = next((item for item in matches if item[1]["internal"]), None)
            chosen = internal
            if not chosen and matches and self.txid not in [txid for txid, _read in matches]:
                chosen = matches[0]
            if chosen and (chosen[0] != self.txid or chosen[1]["internal"]):
                txid, read = chosen
                values = {"txid": txid, "checked_at": fields.Datetime.now()}
                if read["internal"]:
                    values["state"] = "sent"
                self._bsv_commit(values, direct=True, expected=("approved",))

    @api.model
    def _bsv_check_open(self, networks=None):
        """Check the approved and sent claims of `networks`, or of every network when it is None
        (a part of the scheduled check).

        The refund addresses are read 20 per history call, as the payment addresses are.
        """
        domain = [("state", "in", ("approved", "sent"))]
        if networks is not None:
            domain.append(("invoice_id.network", "in", list(networks)))
        claims = self.sudo().search(domain)
        reading = claims.filtered(lambda claim: claim._bsv_needs_history())
        answers = self._bsv_read_history(reading)
        # End the snapshot the history read opened, so the first lock below starts a new one.
        self.env["ir.cron"]._commit_progress()
        for claim in claims:
            try:
                locked = claim.try_lock_for_update(allow_referencing=True)
            except CONCURRENCY_ERRORS:
                self.env["ir.cron"]._rollback_progress()
                self.env.invalidate_all()
                locked = False
            if not locked:
                continue
            # Read the claim again: it can have changed before the lock.
            self.env.invalidate_all()
            if claim.state not in ("approved", "sent"):
                self.env["ir.cron"]._commit_progress()
                continue
            try:
                with self.env.cr.savepoint():
                    # A claim that was not read with the others reads its own address if it needs to.
                    claim._bsv_check(answers.get(claim.invoice_id.network) if claim in reading else None)
            except CONCURRENCY_ERRORS:
                _logger.info("Refund %s is busy and is checked again later.", claim.name)
            except Exception:  # noqa: BLE001 - one claim must not stop the others
                _logger.exception("Checking refund %s failed.", claim.name)
            self.env["ir.cron"]._commit_progress()

    @api.model
    def _bsv_read_history(self, claims):
        """The history of the refund addresses of `claims`, 20 addresses per call:
        `{network: {family: {address: entry}}}`."""
        service_model = self.env["payment.bsv.service"].sudo()
        result = {}
        for network in ("main", "test"):
            addresses = list(dict.fromkeys(
                claims.filtered(lambda claim: claim.invoice_id.network == network).mapped("refund_address")))
            if not addresses:
                continue
            merged = result.setdefault(network, {})
            for start in range(0, len(addresses), ADDRESS_BATCH):
                answers = service_model._history(network, addresses[start:start + ADDRESS_BATCH])
                for family, entries in answers.items():
                    merged.setdefault(family, {})
                    if entries:
                        merged[family].update(entries)
        return result


class PaymentBsvRefundOutput(models.Model):
    _name = "payment.bsv.refund.output"
    _description = "Bitcoin SV refund output"
    _rec_name = "txid"

    _txid_vout_unique = models.Constraint("UNIQUE(txid, vout)")
    _sats_whole = models.Constraint(
        "CHECK (sats >= 0 AND sats = trunc(sats))", _SATS_MESSAGE,
    )

    claim_id = fields.Many2one(
        "payment.bsv.refund", string="Refund", required=True, ondelete="cascade",
    )
    txid = fields.Char(size=64)
    vout = fields.Integer()
    sats = fields.Float(string="Satoshis", digits=(16, 0))
