from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools.translate import LazyTranslate

from ..bsv_core import address as core_address
from ..bsv_core import bip32
from ..bsv_core.errors import BadKey, PrivateKeyRefused

_lt = LazyTranslate(__name__)

PRIVATE_KEY_MESSAGE = _lt("Please provide your extended public key")
# Any other key that does not parse. The reason stays in the core error, not on screen.
BAD_KEY_MESSAGE = _lt("Invalid account key format.")


def looks_private(text):
    """True when the text is an extended private key. The text is never kept or logged."""
    if not text or not isinstance(text, str):
        return False
    text = text.strip()
    if text.startswith(("xprv", "tprv")):
        return True
    try:
        bip32.parse(text)
    except PrivateKeyRefused:
        return True
    except BadKey:
        return False
    return False


def refuse_private_keys(env, vals_list, field_names):
    """Raise before anything is written when a value is an extended private key."""
    for vals in vals_list:
        for name in field_names:
            if looks_private(vals.get(name)):
                raise ValidationError(env._(PRIVATE_KEY_MESSAGE))


class PaymentBsvKey(models.Model):
    _name = "payment.bsv.key"
    _description = "Bitcoin SV wallet key"

    _xpub_unique = models.Constraint(
        "UNIQUE(xpub)", "Key must be unique.",
    )
    _next_index_positive = models.Constraint(
        "CHECK (next_index >= 0)", "Please enter a positive whole number.",
    )

    xpub = fields.Char(string="Extended public key", required=True, groups="base.group_system")
    network = fields.Selection(
        [("main", "Main"), ("test", "Test")], string="Network", readonly=True,
    )
    depth = fields.Integer(string="Depth", readonly=True)
    fingerprint = fields.Char(string="Fingerprint", size=8, readonly=True)
    next_index = fields.Integer(string="Next address index", default=0)
    confirmed = fields.Boolean(string="Addresses confirmed", default=False)
    confirmed_by = fields.Many2one("res.users", string="Confirmed by")
    confirmed_date = fields.Datetime(string="Confirmed on")

    @api.depends("fingerprint", "network")
    @api.depends_context("lang")
    def _compute_display_name(self):
        networks = dict(self._fields["network"]._description_selection(self.env))
        for key in self:
            tail = (key.fingerprint or "")[-6:]
            key.display_name = self.env._(
                "Key %(tail)s %(network)s", tail=tail, network=networks.get(key.network, ""))

    @api.model
    def _key_values(self, xpub):
        """Values read from an extended public key. Raises ValidationError on any bad key."""
        try:
            key = bip32.parse(xpub.strip())
        except PrivateKeyRefused:
            raise ValidationError(self.env._(PRIVATE_KEY_MESSAGE))
        except BadKey:
            raise ValidationError(self.env._(BAD_KEY_MESSAGE))
        return {
            "xpub": xpub.strip(),
            "network": key.network,
            "depth": key.depth,
            "fingerprint": bip32.fingerprint(key).hex(),
        }

    def _bsv_address(self, index):
        """Receive address `index` of this key (child 0, then child `index`)."""
        self.ensure_one()
        key = bip32.parse(self.sudo().xpub)
        return core_address.address_from_pubkey(bip32.receive_pubkey(key, index), key.network)

    @api.model_create_multi
    def create(self, vals_list):
        refuse_private_keys(self.env, vals_list, ("xpub",))
        vals_list = [dict(vals, **self._key_values(vals["xpub"] or "")) if "xpub" in vals else vals
                     for vals in vals_list]
        # Checked here so that a database error, which quotes the value, never happens.
        stored = set(self.sudo().search([("xpub", "in", [v["xpub"] for v in vals_list
                                                          if v.get("xpub")])]).mapped("xpub"))
        seen = set()
        for vals in vals_list:
            xpub = vals.get("xpub")
            if xpub and (xpub in stored or xpub in seen):
                raise ValidationError(self.env._("Key must be unique."))
            seen.add(xpub)
        return super().create(vals_list)

    def write(self, vals):
        refuse_private_keys(self.env, [vals], ("xpub",))
        if "xpub" in vals:
            vals = dict(vals, **self._key_values(vals["xpub"] or ""))
            if any(key.sudo().xpub != vals["xpub"] for key in self):
                raise ValidationError(self.env._(
                    "These fields cannot be modified: %(fields)s",
                    fields=self.env._("Extended public key")))
        if "next_index" in vals:
            for key in self:
                if vals["next_index"] < key.next_index:
                    raise ValidationError(self.env._("The address counter is never lowered."))
        return super().write(vals)
