"""Shared set-up of the tests that run the module against the mock chain."""

from unittest.mock import patch

from odoo.tests.common import TransactionCase

from ..bsv_core.headers import check_headers as real_check_headers
from .mock_chain import MockChain
from .test_key_setup import XPUB0

CHAIN_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_chain"


def skip_proof_of_work(headers, network, mode="full", prev=None, below_targets=()):
    """The crafted blocks of the mock chain have no proof of work: check everything else."""
    return real_check_headers(headers, network, "floor_only", prev, below_targets)


class ChainCase(TransactionCase):
    """A database with the mock chain installed, a small header window and no proof of work."""

    main_blocks = 170
    test_blocks = 60
    window = {"main": 160, "test": 30}
    proof_of_work = False

    def setUp(self):
        super().setUp()
        # The separate cursors of the module then share the test's transaction. An HTTP test
        # case has entered the test mode for the whole class already.
        if not type(self)._registry_patched:
            self.enterContext(self.registry_test_mode())
        self.mc = MockChain(main_blocks=self.main_blocks, test_blocks=self.test_blocks)
        self.mc.install(self)
        if self.window:
            self.enterContext(patch.dict(CHAIN_MODULE + ".FIRST_SYNC", self.window))
        if not self.proof_of_work:
            self.enterContext(patch(CHAIN_MODULE + ".check_headers", skip_proof_of_work))
        self.Chain = self.env["payment.bsv.chain"]
        self.Header = self.env["payment.bsv.header"]
        self.Service = self.env["payment.bsv.service"]
        self.provider = self.env.ref("payment_bsv.payment_provider_bsv")

    def chain_row(self, network="main"):
        return self.Chain.search([("network", "=", network)])

    def step(self, network="main", **kwargs):
        kwargs.setdefault("force", True)
        return self.chain_row(network)._step(**kwargs)

    def stored(self, network="main"):
        return self.Header.search([("network", "=", network)], order="height")

    def make_invoice(self, address, network="main"):
        """A payment record with the least data, for tests that need an output row."""
        key = self.env["payment.bsv.key"].create({"xpub": XPUB0["extended_key"]})
        method = self.env.ref("payment_bsv.payment_method_bsv")
        tx = self.env["payment.transaction"].create({
            "provider_id": self.provider.id, "payment_method_id": method.id, "amount": 10.0,
            "currency_id": self.env.company.currency_id.id,
            "partner_id": self.env.user.partner_id.id,
            "reference": "BSV-CHAIN-%s" % address[-6:],
        })
        return self.env["payment.bsv.invoice"].create({
            "transaction_id": tx.id, "key_id": key.id, "derivation_index": 0,
            "address": address, "network": network,
        })
