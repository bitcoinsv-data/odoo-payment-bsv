import base64
import csv
import io
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

from odoo import fields, models

from ..bsv_core import amounts as core_amounts
from ..bsv_core import lifecycle
from ..bsv_core.errors import CoreError

# One row per payment, amounts in BSV. The transaction and the status follow the first fourteen
# columns.
COLUMNS = [
    "Date", "InvoiceId", "OrderId", "Category", "PaymentMethodId", "Confirmed", "Address",
    "PaymentCurrency", "PaymentAmount", "PaymentMethodFee", "LightningAddress", "InvoiceCurrency",
    "InvoiceCurrencyAmount", "Rate", "TransactionId", "InvoiceStatus", "InvoiceExceptionStatus",
]
# The status names written in the file.
STATUS_NAMES = {
    "new": "New", "processing": "Processing", "expired": "Expired", "invalid": "Invalid",
    "settled": "Settled",
}
EXCEPTION_NAMES = {
    "none": "", "paid_late": "PaidLate", "paid_partial": "PaidPartial", "marked": "Marked",
    "paid_over": "PaidOver",
}


def _text(value):
    """Text a spreadsheet would run as a formula gets a leading quote."""
    if value and value[0] in "=+-@" + chr(9) + chr(13):
        return "'" + value
    return value


def _kept(invoice):
    """The counted outputs that still count: not gone, not dropped by a conflict."""
    return invoice.output_ids.filtered(lambda o: o.counted and not lifecycle._dropped(o))


def _flag(value):
    return "true" if value else "false"


def _coins(sats):
    """Satoshis as BSV, with 8 decimals."""
    return format(Decimal(int(sats)).scaleb(-8), "f")


def _money(value, currency):
    """An amount with the decimals of the currency, or an empty text for no amount."""
    if not value:
        return ""
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return ""
    places = Decimal(1).scaleb(-currency.decimal_places)
    return format(amount.quantize(places, rounding=ROUND_HALF_EVEN), "f")


def _paid(sats, rate, currency):
    """The value of a payment in the invoice currency at the invoice rate."""
    try:
        return format(core_amounts.fiat_value(int(sats), rate, currency.decimal_places), "f")
    except CoreError:
        return ""


class PaymentBsvExport(models.TransientModel):
    _name = "payment.bsv.export"
    _description = "Export Bitcoin SV payments"

    date_from = fields.Date(string="From")
    date_to = fields.Date(string="To")
    provider_ids = fields.Many2many(
        "payment.provider", string="Providers", domain=[("code", "=", "bsv")],
    )
    data = fields.Binary(string="File", attachment=False, readonly=True)
    filename = fields.Char(readonly=True)

    def _invoices(self):
        """The payments in range. Plain New and Expired payments without money are left out."""
        self.ensure_one()
        domain = []
        if self.date_from:
            domain.append(("created_at", ">=", datetime.combine(self.date_from, time.min)))
        if self.date_to:
            domain.append(("created_at", "<", datetime.combine(self.date_to + timedelta(days=1), time.min)))
        if self.provider_ids:
            domain.append(("provider_id", "in", self.provider_ids.ids))
        invoices = self.env["payment.bsv.invoice"].search(domain, order="created_at, id")
        return invoices.filtered(lambda i: not (
            i.status in ("new", "expired") and i.exception == "none"
            and not _kept(i)))

    def _bsv_time(self, value):
        """Date and time in the time zone of the user."""
        if not value:
            return ""
        return fields.Datetime.context_timestamp(self, value).strftime("%Y-%m-%d %H:%M:%S")

    def _rows(self):
        """One row per counted output, one row for a payment without outputs."""
        self.ensure_one()
        rows = []
        for invoice in self._invoices():
            documents = ", ".join(filter(None, [invoice.document_refs]))
            currency = invoice.currency_id
            rate = _money(invoice.rate, currency)
            head = [
                self._bsv_time(invoice.created_at), _text(invoice.reference), _text(documents),
            ]
            tail = [
                STATUS_NAMES.get(invoice.status, invoice.status),
                EXCEPTION_NAMES.get(invoice.exception, invoice.exception),
            ]
            outputs = _kept(invoice).sorted("id")
            if not outputs:
                rows.append(head + ["", "", "", invoice.address, "", "", "", "", currency.name, "",
                                    rate, ""] + tail)
                continue
            for out in outputs:
                settled = lifecycle._settle_condition(out, invoice.speed_policy or "1")
                rows.append(head + [
                    "On-Chain", "BSV-CHAIN", _flag(settled), invoice.address, "BSV",
                    _coins(out.sats), "0", "", currency.name,
                    _paid(out.sats, invoice.rate, currency), rate, _text(out.txid),
                ] + tail)
        return rows

    def _csv(self):
        """UTF-8, comma separated, dot decimals, with a header row."""
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows(self._rows())
        return buffer.getvalue().encode("utf-8")

    def action_export(self):
        self.ensure_one()
        self.write({
            "data": base64.b64encode(self._csv()).decode("ascii"),
            "filename": "bsv-payments-%s.csv" % fields.Date.context_today(self).strftime("%Y%m%d"),
        })
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/?model=payment.bsv.export&id=%s&field=data"
                   "&filename_field=filename&download=true" % self.id,
            "target": "self",
        }
