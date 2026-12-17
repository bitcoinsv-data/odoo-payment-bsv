"""Shared set-up of the tests that start from the address hand-out."""

from decimal import Decimal

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tools import mute_logger

from ..bsv_core import amounts as core_amounts
from ._check_case import CheckCase

NOT_CREATED = "Bitcoin SV: Technical error. Please try again later."


class HandoutCase(CheckCase):
    """A healthy Bitcoin SV provider with a confirmed wallet key with a synced chain.

    `new_transaction` makes an Odoo transaction the way the payment form would, and `hand_out`
    runs the address hand-out on it. The default network is the test network, because the
    provider settings can then be changed freely (a live provider must keep its gates).
    """

    network = "test"
    patch_commits = True

    def setUp(self):
        super().setUp()
        self.sync()
        self.key = self.key_for(self.network)[0]
        self.key.write({
            "confirmed": True,
            "confirmed_by": self.env.user.id,
            "confirmed_date": fields.Datetime.now(),
        })
        self.provider.write({
            "bsv_key_id": self.key.id, "is_live": self.network == "main",
        })
        self.method = self.env.ref("payment_bsv.payment_method_bsv")
        self.sequence = 0
        self.heal()

    # -- health ----------------------------------------------------------------------------

    def heal(self):
        """Make every gate of the payment form pass at the current time."""
        now = fields.Datetime.now()
        for network in ("main", "test"):
            self.chain_row(network).write({
                "synced": True, "floor_tripped": False, "last_ok_at": now,
                "last_ok_bsva": now, "last_ok_bananablocks": now, "last_ok_bitails": now,
                "last_cron_ok_at": now,
            })
        self.env.ref("payment_bsv.ir_cron_bsv_check").active = True

    # -- transactions ----------------------------------------------------------------------

    def new_transaction(self, amount=10.0, currency=None, provider=None, **values):
        """A draft Bitcoin SV transaction, with links to documents given as field values."""
        self.sequence += 1
        provider = provider or self.provider
        partner = self.env["res.partner"].create({"name": "Buyer", "email": "buyer@example.com"})
        vals = {
            "provider_id": provider.id,
            "payment_method_id": self.method.id,
            "amount": amount,
            "currency_id": (currency or self.env.company.currency_id).id,
            "partner_id": partner.id,
            "reference": "HAND-%s" % self.sequence,
            "operation": "online_redirect",
        }
        vals.update(values)
        return self.env["payment.transaction"].create(vals)

    def hand_out(self, tx):
        """The redirect values the customer gets, as in `_get_processing_values`."""
        return tx._get_specific_rendering_values({})

    def fails(self, tx):
        """The error of a hand-out that fails.

        Not `assertRaises`: it rolls back to a savepoint, and the module's separate cursors
        share the test's transaction here, so the index, alerts and mails would vanish too.
        """
        try:
            with mute_logger("odoo.addons.payment_bsv.models.payment_transaction"):
                self.hand_out(tx)
        except ValidationError as error:
            return error
        raise AssertionError("The hand-out did not fail.")

    def set_state(self, tx, state):
        """Move a transaction as Odoo's own processing would."""
        setter = {"pending": "_set_pending", "cancel": "_set_canceled", "done": "_set_done",
                  "error": "_set_error"}[state]
        args = ("Test error",) if state == "error" else ()
        getattr(tx.with_context(payment_safe_write=True), setter)(*args)

    def handed_out(self, **kwargs):
        """A transaction that has its address, and its payment record."""
        tx = self.new_transaction(**kwargs)
        self.hand_out(tx)
        return tx, tx._bsv_invoice()

    def expected(self, fiat="10.00", rate="54.321", tolerance="0"):
        """`(expected_sats, threshold_sats)` for a price, from the core."""
        return (core_amounts.sats_for(Decimal(fiat), Decimal(rate)),
                core_amounts.threshold_sats(Decimal(fiat), Decimal(rate), Decimal(tolerance)))

    def mark(self, invoice, target, **extra):
        """What a merchant button does: write a decision and let Odoo process it."""
        values = {
            "odoo_target": target, "accepted_by": self.env.user.id,
            "accepted_at": fields.Datetime.now(),
        }
        values.update(extra)
        invoice._bsv_apply_target(values)
        self.env.invalidate_all()
