"""What the customer page shows: its texts, amounts, QR codes and the status version."""

import calendar
import functools
import hashlib
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

import qrcode
import qrcode.constants
import qrcode.image.svg
from markupsafe import Markup

from odoo import fields, models
from odoo.tools.misc import formatLang

from ..bsv_core import bip21, lifecycle
from .payment_bsv_refund import CLAIM_TEXTS, CLAIM_TITLE

CHAIN_NAME = "Bitcoin SV"
SVG_PATH = re.compile(r'<path[^>]* d="([^"]*)"')
SVG_VIEW_BOX = re.compile(r'viewBox="([^"]*)"')
SENTENCE_END = re.compile(r"(?<=\.)\s+")

# Poll interval in seconds for each page kind: New and Processing 5, Expired while watched 30.
POLL_FAST = 5
POLL_SLOW = 30

# The route of "Return to {shop}": it leads on to Odoo's own status page.
RETURN_ROUTE = "/payment/bsv/return"
# The timer line shows only in the last 5 minutes.
TIMER_SECONDS = 300

STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "src"
PAGE_ASSETS = ("js/bsv_pay.js", "css/bsv_pay.css")


@functools.lru_cache(maxsize=1)
def static_version():
    """A short hash of the page script and style, so a changed file gets a new URL."""
    digest = hashlib.sha256()
    for name in PAGE_ASSETS:
        digest.update((STATIC_DIR / name).read_bytes())
    return digest.hexdigest()[:10]


STATUS_ICONS = {
    "processing": "schedule",
    "settled": "check_circle",
    "expired": "cancel",
}


def qr_svg(data):
    """An inline SVG QR code for `data` (error correction M, border 4).

    The QR code has no text alternative; the address and the amount are
    also shown as text next to it.
    """
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
    code.add_data(data)
    code.make(fit=True)
    raw = code.make_image(image_factory=qrcode.image.svg.SvgPathImage).to_string().decode()
    path = SVG_PATH.search(raw).group(1)
    view_box = SVG_VIEW_BOX.search(raw).group(1)
    return Markup(
        '<svg xmlns="http://www.w3.org/2000/svg" class="bsv-qr-svg" aria-hidden="true" '
        'viewBox="%s" shape-rendering="crispEdges">'
        '<rect width="100%%" height="100%%" fill="#fff"/><path d="%s" fill="#000"/></svg>'
    ) % (view_box, path)


def round_to_significant(value, decimals):
    """`(rounded, decimals)`: `value` rounded to `decimals`, with one more decimal at a time
    while the rounding changes it by 1 % or more.
    """
    if value:
        while True:
            rounded = value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
            if abs(rounded - value) / abs(value) < Decimal("0.01"):
                return rounded, decimals
            decimals += 1
    return value, decimals


def epoch_ms(value):
    """Milliseconds since the epoch of a naive UTC datetime."""
    return calendar.timegm(value.timetuple()) * 1000 + value.microsecond // 1000


class PaymentBsvInvoice(models.Model):
    _inherit = "payment.bsv.invoice"

    # === STATE OF THE PAGE === #

    def _bsv_page_kind(self):
        """Which screen the page shows: Expired, Invalid and Marked invalid share one."""
        self.ensure_one()
        status, exception = self.status, self.exception
        if status == "processing" or (status == "new" and self._bsv_seen_in_full()):
            return "processing"
        if status == "new" and self._bsv_countdown_seconds() == 0 and self._bsv_money_seen():
            # Not paid in full, and the check has not closed it yet. The customer sees what to do.
            return "expired"
        if status == "new":
            return "partial" if exception == "paid_partial" else "new"
        if status == "settled":
            return "settled"
        return "expired"

    def _bsv_page_version(self):
        """The text the page script compares to find out whether the status changed."""
        self.ensure_one()
        version = "%s/%s/%s" % (self.status, self.exception, int(self.received_sats or 0))
        kind = self._bsv_page_kind()
        if self.status == "new" and self._bsv_countdown_seconds() == 0:
            # Time ran out while the server still keeps the payment open: the page changes (the
            # pay block goes and the return button shows), so a page that is open sees the change.
            version += "/timeout"
        if kind == "expired" and not self.received_sats and self._bsv_money_seen():
            # A payment was listed that does not count yet: the page changes already.
            version += "/seen"
        if self.status == "new" and kind == "processing":
            version += "/full"
        return version

    def _bsv_money_seen(self):
        """Whether a payment reached the address, counted already or not. A double spend and a
        payment that vanished are none."""
        self.ensure_one()
        return bool(
            int(self.received_sats or 0) > 0 or self.large_txids or self._bsv_unread()
            or self.output_ids.filtered(lambda o: not o.before_issue and not lifecycle._dropped(o)))

    def _bsv_seen_in_full(self):
        """Whether a payment that is still New when the time is over was paid in full.

        One of its transactions vanished for the moment, or it waits for the second data service.
        """
        self.ensure_one()
        if self._bsv_countdown_seconds() > 0:
            return False
        seen = self.output_ids.filtered(
            lambda o: not o.before_issue and not lifecycle._conflicted(o)
            and o.on_time and (o.counted or (o.raw_ok and o.final and not o.gone)))
        return bool(seen) and sum(seen.mapped("sats")) >= self.threshold_sats

    def _bsv_poll_seconds(self):
        """Seconds until the page asks again; 0 stops the polling."""
        self.ensure_one()
        if self.status in ("new", "processing"):
            return POLL_FAST
        if self.status == "expired" and self.watching:
            return POLL_SLOW
        return 0

    def _bsv_due_sats(self):
        """Satoshis still to be paid, in every status (never below 0)."""
        self.ensure_one()
        return max(int(self.expected_sats or 0) - int(self.received_sats or 0), 0)

    def _bsv_order_names(self):
        """Names of the orders and invoices this payment is for."""
        self.ensure_one()
        names = []
        for documents in self.transaction_id.sudo()._bsv_documents():
            if documents:
                names.extend(documents.mapped("name"))
        return names

    # === TEXTS === #

    def _bsv_page_texts(self):
        """Every customer text of the page in the language of the environment."""
        _ = self.env._
        texts = {
            "expiry_info": _("This invoice will expire in"),
            "partial_payment_info": _("The invoice hasn't been paid in full."),
            "still_due": _("Please send {amount}\nto the address below."),
            "view_details": _("View Details"),
            "invoice_id": _("Invoice ID"),
            "order_id": _("Order ID"),
            "total_price": _("Total Price"),
            "total_fiat": _("Total Fiat"),
            "exchange_rate": _("Exchange Rate"),
            "amount_paid": _("Amount Paid"),
            "amount_due": _("Amount Due"),
            "address": _("Address"),
            "payment_received": _("Payment Received"),
            "payment_received_body": _("Your payment has been received and is now processing."),
            "payment_received_confirmations": _(
                "Once your payment has received {count} confirmations on the {chain} blockchain, "
                "your invoice will be settled."),
            "invoice_paid": _("Invoice Paid"),
            "invoice_expired": _("Invoice Expired"),
            "invoice_expired_body": _(
                "An invoice is only valid for {minutes} minutes.\n\n"
                "Return to {shop} if you would like to resubmit a payment."),
            "invoice_paidpartial_body": _(
                "An invoice is only valid for {minutes} minutes.\n\n"
                "This invoice expired with partial payment. Please contact us, so that we can "
                "fulfill your order."),
            "invoice_paidlate_body": _(
                "An invoice is only valid for {minutes} minutes.\n\n"
                "This invoice was paid after expiration. Please contact us, so that we can fulfill "
                "your order."),
            "invoice_unconfirmed_body": _(
                "This invoice has payments that failed to confirm on time. Please contact us, so "
                "that we can fulfill your order."),
            "return_to_store": _("Return to {shop}"),
            "contact_us": _("Contact us"),
            "copy": _("Copy"),
            "copy_confirm": _("Copied"),
            "rate_line": _("1 BSV = {rate} {currency}"),
            "pay_in_wallet": _("Pay in wallet"),
            "powered_by_coingecko": _("Powered by CoinGecko"),
        }
        # The accessible name of a copy button: the button text, then the label of what it copies.
        texts["copy_amount_label"] = "%s %s" % (texts["copy"], texts["amount_due"])
        texts["copy_address_label"] = "%s %s" % (texts["copy"], texts["address"])
        return texts

    def _bsv_status_block(self, texts, kind):
        """`(title, paragraphs)` of the status block for a screen."""
        self.ensure_one()
        title = False
        paragraphs = []
        # A part-paid invoice that is still payable has its two lines inside the pay block,
        # which shows only while the invoice is active.
        if kind == "processing":
            title = texts["payment_received"]
            paragraphs = [texts["payment_received_body"]]
            needed = self._bsv_confirmations_needed()
            if needed:
                paragraphs.append(texts["payment_received_confirmations"].format(
                    count=needed, chain=CHAIN_NAME))
        elif kind == "settled":
            title = texts["invoice_paid"]
        elif kind == "expired":
            title = texts["invoice_expired"]
            minutes = self.invoice_expiration
            # A customer who has paid is never asked to pay again.
            if self.status == "expired" and self.exception == "paid_late":
                body = texts["invoice_paidlate_body"].format(minutes=minutes)
            elif (self.status == "invalid" and self.exception != "marked"
                    and self._bsv_money_seen()):
                body = texts["invoice_unconfirmed_body"]
            # The partial text shows when more than 0 is paid and more than 0 is still due.
            elif int(self.received_sats or 0) > 0 and self._bsv_due_sats() > 0:
                body = texts["invoice_paidpartial_body"].format(minutes=minutes)
            elif self._bsv_money_seen():
                # Closed by the merchant, or a payment was seen that does not count yet. The first
                # and the last sentence of the part-paid text fit here: how long an invoice is
                # valid, and to contact the shop.
                sentences = SENTENCE_END.split(
                    texts["invoice_paidpartial_body"].format(minutes=minutes))
                return title, sentences[-1:] if self.status == "invalid" else [
                    sentences[0], sentences[-1]]
            else:
                body = texts["invoice_expired_body"].format(
                    minutes=minutes, shop=self.company_id.name or "")
            paragraphs = body.split("\n\n")
        return title, paragraphs

    def _bsv_confirmations_needed(self):
        """Confirmations the setting asks for; 0 when an unconfirmed payment is enough."""
        self.ensure_one()
        try:
            return max(int(self.speed_policy or 0), 0)
        except ValueError:
            return 0

    # === VALUES FOR THE TEMPLATES === #

    def _bsv_page_values(self):
        """What the page templates need (the invoice must be read with `sudo()`)."""
        self.ensure_one()
        texts = self._bsv_page_texts()
        kind = self._bsv_page_kind()
        company = self.company_id
        shop = company.name or ""
        title, paragraphs = self._bsv_status_block(texts, kind)
        due = self._bsv_due_sats()
        # "Return to {shop}" is on every result screen, except when the customer has paid and Odoo
        # does not know it: the way back leads to the payment step of the shop then. "Contact us" is
        # the footer link, shown only when the company has an email address.
        # After expiry a payment the server still keeps New (the check decides) has no pay block, so
        # it has the button too.
        if kind == "processing":
            way_back = self.status == "processing" or self.odoo_target == "pending"
        elif kind == "expired":
            way_back = not self._bsv_money_seen()
        else:
            way_back = kind == "settled" or self._bsv_countdown_seconds() == 0
        return_url = RETURN_ROUTE if way_back else False
        contact_url = "mailto:%s" % company.email if company.email else False
        values = {
            "invoice": self,
            "tx": self.transaction_id,
            "t": texts,
            "kind": kind,
            "shop": shop,
            "order_names": self._bsv_order_names(),
            "status_title": title,
            "status_paragraphs": paragraphs,
            "status_icon": STATUS_ICONS.get(kind),
            "still_due_lines": texts["still_due"].format(
                amount="%s BSV" % bip21.format_amount(due)).split("\n"),
            "return_url": return_url,
            "return_label": texts["return_to_store"].format(shop=shop),
            "contact_url": contact_url,
            "total_text": "%s BSV" % bip21.format_amount(int(self.expected_sats or 0)),
            "paid_text": "%s BSV" % bip21.format_amount(int(self.received_sats or 0)),
            "due": due,
            "due_number": bip21.format_amount(due),
            "due_text": "%s BSV" % bip21.format_amount(due),
            "rate_text": texts["rate_line"].format(
                rate=self._bsv_rate_text(), currency=self.currency_id.name or ""),
            "credit": texts["powered_by_coingecko"] if self.rate_credit else False,
            # At expiry the invoice is Expired, and an Expired invoice offers no
            # payment: the pay block (the timer line with it) shows only while time is left.
            "show_pay": kind in ("new", "partial") and self._bsv_countdown_seconds() > 0,
            "countdown_text": self._bsv_countdown_text(),
            "timer_hidden": self._bsv_countdown_seconds() >= TIMER_SECONDS,
            "static_version": static_version(),
        }
        if values["show_pay"]:
            # "Pay in wallet" opens the same link as the QR code.
            uri = bip21.payment_uri(self.address, due or int(self.expected_sats or 0))
            values["qr_uri"] = qr_svg(uri)
            values["pay_uri"] = uri
        return values

    def _bsv_rate_text(self):
        """The rate with the currency's decimals, more when the rate is small, in the number
        format of the language."""
        self.ensure_one()
        try:
            rate = Decimal(self.rate or "")
        except InvalidOperation:
            return self.rate or ""
        rounded, decimals = round_to_significant(rate, self.currency_id.decimal_places or 0)
        return formatLang(self.env, float(rounded), digits=decimals, rounding_method="HALF-UP")

    def _bsv_countdown_seconds(self):
        """Seconds left until the invoice expires, from the server clock."""
        self.ensure_one()
        if not self.expires_at:
            return 0
        return max(int((self.expires_at - fields.Datetime.now()).total_seconds()), 0)

    def _bsv_countdown_text(self):
        """The time left as mm:ss (the script takes over in the browser)."""
        left = self._bsv_countdown_seconds()
        return "%02d:%02d" % (left // 60, left % 60)

    def _bsv_page_data(self):
        """Attributes of the page root: version, poll seconds and times."""
        self.ensure_one()
        return {
            "version": self._bsv_page_version(),
            "poll": self._bsv_poll_seconds(),
            "expires_at": epoch_ms(self.expires_at) if self.expires_at else 0,
            "server_now": epoch_ms(fields.Datetime.now()),
            "return_url": RETURN_ROUTE,
        }

    def _bsv_render_fragments(self, values):
        """The four parts of the page that change with the status, as HTML (the poll answer)."""
        qweb = self.env["ir.qweb"]
        return {
            "html": str(qweb._render("payment_bsv.pay_status", values)),
            "pay": str(qweb._render("payment_bsv.pay_block", values)),
            "details": str(qweb._render("payment_bsv.pay_details", values)),
            "actions": str(qweb._render("payment_bsv.pay_actions", values)),
        }


class PaymentBsvRefund(models.Model):
    _inherit = "payment.bsv.refund"

    def _bsv_page_values(self, error=False, entered=False, message=False):
        """What the claim page template needs. Read the claim with `sudo()`.

        It shows the available claim and the form while an address
        is awaited, and a Claims table once the customer has made one.
        """
        self.ensure_one()
        env = self.env
        texts = {key: env._(CLAIM_TEXTS[key]) for key in CLAIM_TEXTS
                 if key not in ("claim_title", "claim_submitted_approval", "claim_submitted_payment")}
        reference = self.invoice_id.transaction_id.reference
        waiting = self.state == "waiting_address"
        labels = dict(self._fields["state"]._description_selection(env))
        rows = [{
            "destination": self.refund_address,
            "method": "BSV",
            "amount": self.amount_text,
            "status": labels[self.state],
        }] if self.refund_address else []
        return {
            "claim": self,
            "texts": texts,
            "claim_title": env._(CLAIM_TITLE) % reference,
            "claim_message": message,
            "claim_amount": self.amount_text if waiting else False,
            "claim_form": waiting,
            "claim_rows": rows,
            "claim_action": "/payment/bsv/refund/%s" % self.id,
            "claim_error": error,
            "claim_entered": entered,
            "static_version": static_version(),
        }

    def _bsv_submitted_message(self):
        """The one-time message after the address was submitted."""
        self.ensure_one()
        key = "claim_submitted_payment" if self.state == "approved" else "claim_submitted_approval"
        return self.env._(CLAIM_TEXTS[key]) % {
            "amount": self.amount_text, "address": self.refund_address}
