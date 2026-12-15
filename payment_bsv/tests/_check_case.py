"""Shared set-up of the tests that run the check procedure against the mock chain."""

import math
from datetime import timedelta
from unittest.mock import patch

from odoo import fields

from ._chain_case import ChainCase
from .mock_chain import make_tx
from .test_key_setup import TPUB0, XPUB0, receive_addresses

IR_CRON = "odoo.addons.base.models.ir_cron.IrCron"


class CheckCase(ChainCase):
    """A database with a synced chain, a clock the test controls and no budget limits.

    `make_payment` creates a Bitcoin SV payment (a transaction plus its record) directly, as the
    hand-out would. `run` runs the check procedure; commits are switched off because the test
    owns the transaction. `process` runs Odoo's processing job on the queued payment data.
    """

    network = "test"
    sats = 100000
    patch_commits = True

    def setUp(self):
        super().setUp()
        self.clock = fields.Datetime.now()
        self.enterContext(patch.object(
            fields.Datetime, "now", staticmethod(lambda *args: self.clock)))
        if self.patch_commits:
            self.enterContext(patch.object(
                type(self.env["ir.cron"]), "_commit_progress", lambda *a, **k: math.inf))
        self.Invoice = self.env["payment.bsv.invoice"]
        self.Output = self.env["payment.bsv.output"]
        self.env["payment.bsv.service"].search([]).write({"budget_per_min": 0, "budget_per_day": 0})
        self.env.user.email = "merchant@example.com"
        self._keys = {}
        self._used = {"main": 0, "test": 0}

    # -- time and chain --------------------------------------------------------------------

    def advance(self, seconds):
        self.clock = self.clock + timedelta(seconds=seconds)

    @property
    def chain(self):
        return self.mc.chains[self.network]

    def sync(self):
        """The first chain step: the header store and the agreed tip."""
        for network in ("main", "test"):
            result = self.step(network)
            self.assertTrue(result["agreed"], result)

    def pay(self, address, sats, confirmed=False, network=None, **kwargs):
        """The payer sends `sats` to `address` from a transaction that has a known parent."""
        chain = self.mc.chains[network or self.network]
        parent = make_tx([(b"Q", int(sats) + 1000)])
        chain.known[parent.txid] = parent
        kwargs.setdefault("parent", (parent.txid, 0))
        return chain.pay(address, sats, confirmed=confirmed, **kwargs)

    # -- payments --------------------------------------------------------------------------

    def key_for(self, network):
        if network not in self._keys:
            case = XPUB0 if network == "main" else TPUB0
            self._keys[network] = (
                self.env["payment.bsv.key"].create({"xpub": case["extended_key"]}), case)
        return self._keys[network]

    def make_payment(self, network=None, expected=None, threshold=None, speed="1",
                     expires_in=15, monitoring=1440, reference=None, invoices=None,
                     customer_email="customer@example.com", **extra):
        """A new Bitcoin SV payment, as the hand-out would leave it."""
        network = network or self.network
        key, case = self.key_for(network)
        index = self._used[network]
        self._used[network] += 1
        address = receive_addresses(case)[index]
        expected = expected or self.sats
        threshold = threshold or expected
        chain = self.chain_row(network)
        method = self.env.ref("payment_bsv.payment_method_bsv")
        partner = self.env["res.partner"].create({"name": "Customer", "email": customer_email})
        tx_values = {
            "provider_id": self.provider.id, "payment_method_id": method.id,
            "amount": 10.0, "currency_id": self.env.company.currency_id.id,
            "partner_id": partner.id,
            "reference": reference or "BSV-%s-%s" % (network, index),
        }
        if invoices:
            tx_values["invoice_ids"] = [(6, 0, invoices.ids)]
        tx = self.env["payment.transaction"].create(tx_values)
        values = {
            "transaction_id": tx.id, "key_id": key.id, "derivation_index": index,
            "address": address, "network": network, "is_live": network == "main",
            "currency_id": tx.currency_id.id, "fiat_amount": 10.0,
            "expected_sats": expected, "threshold_sats": threshold,
            "speed_policy": speed, "invoice_expiration": expires_in,
            "monitoring_expiration": monitoring, "created_at": self.clock,
            "expires_at": self.clock + timedelta(minutes=expires_in),
            "monitoring_ends_at": self.clock + timedelta(minutes=expires_in + monitoring),
            "issued_height": chain.agreed_height, "expiry_height": chain.agreed_height,
            "next_check_at": self.clock,
        }
        values.update(extra)
        return self.Invoice.create(values)

    def make_customer_invoice(self, amount=10.0):
        """A posted customer invoice that a payment can be linked to."""
        invoice = self.env["account.move"].create({
            "move_type": "out_invoice", "partner_id": self.env.user.partner_id.id,
            "invoice_line_ids": [(0, 0, {"name": "Goods", "quantity": 1, "price_unit": amount})],
        })
        invoice.action_post()
        return invoice

    # -- running ---------------------------------------------------------------------------

    def run_check(self, seconds=60, network=None):
        """Move the clock on and run the check procedure once."""
        self.advance(seconds)
        self.Invoice._bsv_run([network] if network else None)
        self.env.invalidate_all()

    def process(self):
        """Odoo's processing job: apply the queued targets to the transactions."""
        self.env.invalidate_all()
        self.env["payment.transaction"].sudo()._run_processing()
        self.env.invalidate_all()

    def settle_check(self, seconds=60):
        self.run_check(seconds)
        self.process()

    def outputs(self, invoice):
        return invoice.output_ids.sorted("id")

    def state(self, invoice):
        invoice.transaction_id.invalidate_recordset()
        return invoice.transaction_id.state
