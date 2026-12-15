from odoo import fields, models


class PaymentBsvHeader(models.Model):
    _name = "payment.bsv.header"
    _description = "Bitcoin SV block header (best chain)"
    _rec_name = "block_hash"

    _height_unique = models.Constraint("UNIQUE(network, height)")
    _hash_unique = models.Constraint("UNIQUE(network, block_hash)")

    network = fields.Selection([("main", "Main"), ("test", "Test")], required=True)
    height = fields.Integer(required=True)
    block_hash = fields.Char(required=True)
    prev_hash = fields.Char()
    merkle_root = fields.Char()
    bits = fields.Integer()
    time = fields.Integer()
    chain_work = fields.Char()
