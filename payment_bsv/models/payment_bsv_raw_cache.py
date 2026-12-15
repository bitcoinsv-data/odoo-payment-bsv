from datetime import timedelta

from odoo import api, fields, models

from ..bsv_core import tx as core_tx


class PaymentBsvRawCache(models.Model):
    """Raw transactions read for a double-spend check, kept between runs.

    A check that stops part way (the call budget of the minute) goes on at the next run instead
    of reading every parent again. Only transactions that hash to their txid are kept. The daily
    step deletes entries older than one day.
    """
    _name = "payment.bsv.raw.cache"
    _description = "Bitcoin SV raw transaction kept for the double-spend check"

    network = fields.Char(required=True)
    txid = fields.Char(size=64, required=True, index=True)
    raw_hex = fields.Text(required=True)

    @api.model
    def _cached(self, network, txids):
        """`{txid: raw hex}` for the transactions that are kept."""
        rows = self.sudo().search([("network", "=", network), ("txid", "in", list(txids))])
        return {row.txid: row.raw_hex for row in rows}

    @api.model
    def _keep(self, network, txid, raw_hex):
        """Keep a raw transaction that hashes to `txid`."""
        if core_tx.txid(bytes.fromhex(raw_hex)) != txid.lower():
            return
        if not self.sudo().search_count([("network", "=", network), ("txid", "=", txid)]):
            self.sudo().create({"network": network, "txid": txid, "raw_hex": raw_hex})

    @api.model
    def _gc_old(self):
        """Delete what is older than one day (the daily step)."""
        self.sudo().search([("create_date", "<", fields.Datetime.now() - timedelta(days=1))]).unlink()
