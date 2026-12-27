from markupsafe import Markup, escape

from odoo import api, fields, models

_SATS_MESSAGE = "Satoshi amounts are whole numbers and never negative."


class PaymentBsvOutput(models.Model):
    _name = "payment.bsv.output"
    _description = "Bitcoin SV payment output"
    _order = "invoice_id, id"
    _rec_name = "txid"

    _txid_vout_unique = models.Constraint("UNIQUE(txid, vout)")
    _sats_whole = models.Constraint(
        "CHECK (sats >= 0 AND sats = trunc(sats))", _SATS_MESSAGE,
    )

    invoice_id = fields.Many2one(
        "payment.bsv.invoice", string="Payment", required=True, ondelete="cascade",
    )
    txid = fields.Char(size=64, index=True)
    vout = fields.Integer()
    sats = fields.Float(string="Satoshis", digits=(16, 0))
    first_listed_at = fields.Datetime()
    first_mined = fields.Boolean()
    on_time = fields.Boolean()
    raw_ok = fields.Boolean()
    coinbase = fields.Boolean()
    final = fields.Boolean()
    double_spend_state = fields.Selection(
        [
            ("pending", "Pending"),
            ("accepted", "Accepted"),
            ("conflict", "Conflict"),
            ("unavailable", "Unavailable"),
            ("too_large", "Too large"),
            ("skipped", "Skipped"),
        ],
        string="Double-spend check",
        default="pending",
    )
    double_spend_instance = fields.Char(string="Broadcaster instance")
    double_spend_detail = fields.Char(string="Double-spend check detail")
    double_spend_submits = fields.Integer(string="Double-spend check submissions", default=0)
    # When a refused transaction was last asked about: it is asked again at most once a minute.
    double_spend_asked_at = fields.Datetime()
    block_hash = fields.Char(size=64)
    block_height = fields.Integer()
    confirmations = fields.Integer()
    counted = fields.Boolean()
    counted_at_settlement = fields.Boolean()
    # Already in a block below the height at which the address was handed out: never counted.
    before_issue = fields.Boolean()
    gone_seen_at = fields.Datetime()
    gone = fields.Boolean()
    replaced_noted = fields.Boolean(
        help="The line saying that this transaction was replaced is on the payment record.")
    noted = fields.Boolean(
        help="A note already reported this money, or it had arrived before the merchant made a "
             "decision.")
    families = fields.Char(
        readonly=True,
        help="The chain data services that listed this transaction for the address, in any check.")

    txid_link = fields.Html(string="Transaction ID", compute="_compute_txid_link", sanitize=False)

    @api.depends("txid", "invoice_id.network")
    def _compute_txid_link(self):
        """The transaction id as a link to the explorer. The test network has no explorer link."""
        for output in self:
            if not output.txid:
                output.txid_link = False
            elif output.invoice_id.network == "main":
                output.txid_link = Markup(
                    '<a href="https://bananablocks.com/tx/%s" target="_blank" rel="noreferrer">%s</a>'
                ) % (output.txid, output.txid)
            else:
                output.txid_link = escape(output.txid)
