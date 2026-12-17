from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..bsv_core import address as core_address
from ..bsv_core import bip32
from ..bsv_core.errors import BadKey, PrivateKeyRefused
from ..models.payment_bsv_key import BAD_KEY_MESSAGE, PRIVATE_KEY_MESSAGE, refuse_private_keys

PREVIEW_COUNT = 10


class PaymentBsvKeySetup(models.TransientModel):
    _name = "payment.bsv.key.setup"
    _description = "Bitcoin SV key setup"

    provider_id = fields.Many2one("payment.provider", string="Provider")
    xpub_input = fields.Char(string="Extended public key")
    addresses_preview = fields.Html(string="First receive addresses", readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        refuse_private_keys(self.env, vals_list, ("xpub_input",))
        return super().create(vals_list)

    def write(self, vals):
        refuse_private_keys(self.env, [vals], ("xpub_input",))
        if "xpub_input" in vals:
            # A new key invalidates what was shown for the old one.
            vals = dict(vals, addresses_preview=False)
        return super().write(vals)

    # === STEPS === #

    def _bsv_parse(self):
        """Parse the pasted key and check it against the provider mode."""
        self.ensure_one()
        text = (self.xpub_input or "").strip()
        if not text:
            raise ValidationError(self.env._(PRIVATE_KEY_MESSAGE))
        try:
            key = bip32.parse(text)
        except PrivateKeyRefused:
            raise ValidationError(self.env._(PRIVATE_KEY_MESSAGE))
        except BadKey:
            raise ValidationError(self.env._(BAD_KEY_MESSAGE))
        provider = self.provider_id
        if not provider:
            raise UserError(self.env._("This action isn't available for this document."))
        return key

    def action_next(self):
        """Check the key and show the receive addresses 0/0 to 0/9."""
        self.ensure_one()
        key = self._bsv_parse()
        rows = Markup("").join(
            Markup("<tr><td>0/%s</td><td>%s</td></tr>") % (
                index, core_address.address_from_pubkey(bip32.receive_pubkey(key, index), key.network))
            for index in range(PREVIEW_COUNT)
        )
        preview = Markup(
            "<p>%s</p><table class='table table-sm'><thead><tr><th>%s</th><th>%s</th></tr></thead>"
            "<tbody>%s</tbody></table>"
        ) % (
            self.env._("Please check that your wallet is generating the same addresses as below."),
            self.env._("Key path"), self.env._("Address"), rows,
        )
        self.write({"addresses_preview": preview})
        return self._bsv_reopen()

    def action_confirm(self):
        """Store the key as confirmed."""
        self.ensure_one()
        self._bsv_parse()
        xpub = self.xpub_input.strip()
        key_model = self.env["payment.bsv.key"].sudo()
        row = key_model.search([("xpub", "=", xpub)], limit=1) or key_model.create({"xpub": xpub})
        row.write({
            "confirmed": True,
            "confirmed_by": self.env.user.id,
            "confirmed_date": fields.Datetime.now(),
        })
        # A main network key turns the provider on in live mode and publishes it. A test network
        # key sets test mode and leaves it unpublished: published follows live, and internal
        # users can still pay with an unpublished provider to test it.
        live = row.network == "main"
        self.provider_id.sudo().write({
            "bsv_key_id": row.id,
            "is_live": live,
            "is_published": live,
            "bsv_connection_status": False,
        })
        self.write({"xpub_input": False})
        # The first scheduled check of the key's network runs at once.
        self.env.ref("payment_bsv.ir_cron_bsv_check").sudo()._trigger()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": self.env._("Bitcoin SV"),
                "message": self.env._("Wallet settings for BSV have been updated."),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    def _bsv_reopen(self):
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Set up a wallet"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }
