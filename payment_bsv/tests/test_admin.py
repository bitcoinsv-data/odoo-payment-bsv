"""The merchant side: buttons, the list, the transaction form, the export."""

import csv
import io
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from ..wizards.payment_bsv_export import COLUMNS
from ._handout_case import HandoutCase
from .test_key_setup import XPUB0
from .test_lifecycle_flows import FlowCase

class AdminCase(FlowCase):
    """The main network with an accounting manager who is not an administrator."""

    def setUp(self):
        super().setUp()
        self.manager = new_test_user(
            self.env, login="bsv_manager", groups="base.group_user,account.group_account_manager")
        self.biller = new_test_user(
            self.env, login="bsv_biller", groups="base.group_user,account.group_account_invoice")

    def held_payment(self):
        """Settled for a posted point of sale order: held, the transaction stays pending."""
        invoice = self.make_payment()
        self.pay(invoice.address, 150000, confirmed=True)
        with patch.object(type(invoice), "_bsv_pos_closed", lambda record: True):
            self.run_check()
        self.process()
        self.assertEqual((invoice.status, invoice.held), ("settled", "pos_closed"))
        self.assertEqual(invoice.transaction_id.state, "pending")
        return invoice

    def late_payment(self, **kwargs):
        """Full payment after the expiry: Expired, Paid late, the transaction cancelled."""
        invoice = self.make_payment(**kwargs)
        self.run_check(16 * 60)
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check(60)
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))
        return invoice

@tagged("post_install", "-at_install", "payment_bsv")
class TestDecisionButtons(AdminCase):

    def test_a_decision_is_checked_again_on_the_fresh_row(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        as_manager = invoice.with_user(self.manager)
        self.assertTrue(as_manager.bsv_can_settle)
        self.env.flush_all()
        # The scheduled check settled the payment after the request read it.
        self.env.cr.execute(
            "UPDATE payment_bsv_invoice SET status = 'settled', odoo_target = 'done' "
            "WHERE id = %s", (invoice.id,))
        with self.assertRaises(UserError):
            as_manager._bsv_decide("settle")
        invoice.invalidate_recordset()
        self.assertEqual((invoice.status, invoice.odoo_target), ("settled", "done"))
        self.assertFalse(invoice.accepted_at)

    def returned(self, invoice, sats, direct):
        """A sent refund claim for `sats` that the check finds paid."""
        txid = "%064x" % (invoice.id + (1 << 20 if direct else 0))
        claim = self.env["payment.bsv.refund"].create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "rate_then",
            "sats_due": sats, "state": "sent", "txid": txid})
        claim._bsv_apply_result(
            {"done": True, "note": False, "outputs": [{"txid": txid, "vout": 0, "sats": sats}]},
            txid, direct=direct)
        self.env.invalidate_all()
        self.process()
        return claim

    def test_a_held_payment_ends_cancelled_when_refunds_returned_everything(self):
        for direct in (True, False):
            invoice = self.held_payment()
            self.returned(invoice, 150000, direct)
            self.assertEqual(invoice.refunded_sats, invoice.received_sats)
            self.assertEqual((invoice.held, invoice.odoo_target, invoice.transaction_id.state),
                             ("none", "cancel", "cancel"))
            self.assertNotIn("action_bsv_accept", dir(invoice))

    def test_the_hold_stays_when_refunds_returned_only_part(self):
        invoice = self.held_payment()
        self.returned(invoice, 50000, False)
        self.assertEqual(invoice.refunded_sats, 50000)
        self.assertEqual((invoice.held, invoice.transaction_id.state), ("pos_closed", "pending"))

    def french(self):
        self.env["res.lang"]._activate_lang("fr_FR")
        self.env["ir.module.module"].search(
            [("name", "=", "payment_bsv")])._update_translations(["fr_FR"], overwrite=True)
        self.env.flush_all()

    def test_mark_settled_from_expired_paid_late_settles_the_transaction_at_once(self):
        invoice = self.late_payment()
        self.assertEqual(invoice.transaction_id.state, "cancel")
        self.assertTrue(invoice.bsv_can_settle)
        self.assertFalse(invoice.output_ids.counted_at_settlement)
        # No dialog: the click acts at once.
        self.assertIs(invoice.with_user(self.manager).action_bsv_mark_settled(), True)
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.exception, invoice.held),
                         ("settled", "marked", "none"))
        self.assertEqual(invoice.accepted_by, self.manager)
        self.assertEqual(invoice.settled_at, fields.Datetime.now())
        self.assertTrue(invoice.output_ids.counted_at_settlement)
        self.assertEqual(invoice.transaction_id.state, "done")
        self.assertTrue(invoice.unusual)
        self.assertTrue(invoice.watching)

    def test_a_decision_writes_no_note_of_its_own_and_the_check_keeps_it(self):
        invoice = self.late_payment()
        invoice.with_user(self.manager)._bsv_decide("settle")

        def marked_notes():
            return [text for text in self.merchant_alerts(invoice) if "Manually confirmed" in text]

        self.assertFalse(marked_notes())
        self.run_check(60)
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "marked", "done"))
        self.assertFalse(marked_notes())
        self.assertEqual(invoice.note_key, "settled/marked")

    def test_mark_invalid_writes_no_note_of_its_own_for_a_payment_that_is_no_longer_watched(self):
        invoice = self.late_payment()
        invoice.watching = False
        self.run_check(60)

        def own_notes():
            return [text for text in self.merchant_alerts(invoice)
                    if text == "Bitcoin SV: Invoice has payments that failed to confirm on time"]

        self.assertFalse(own_notes())
        invoice.with_user(self.manager)._bsv_decide("invalid")
        self.assertEqual((invoice.status, invoice.exception, invoice.watching),
                         ("invalid", "marked", False))
        # Odoo's own line is the only one on the documents; the module adds none.
        self.assertFalse(own_notes())
        self.assertEqual(invoice.note_key, invoice._bsv_note_key())
        self.assertFalse(self.env["mail.mail"].search([("email_to", "like", "merchant@example.com")]))

    def test_mark_settled_is_offered_by_status_only(self):
        invoice = self.make_payment()
        self.assertTrue(invoice.bsv_can_settle)
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        self.assertTrue(invoice.bsv_can_settle)
        self.assertTrue(invoice.bsv_can_invalidate)
        late = self.late_payment()
        self.assertTrue(late.bsv_can_settle)
        claim = self.env["payment.bsv.refund"].create({
            "invoice_id": late.id, "kind": "unbooked", "option": "rate_then",
            "sats_due": 40000, "state": "done"})
        self.assertEqual(late.refunded_sats, 40000)
        self.assertTrue(late.bsv_can_settle)
        claim.sats_due = 100000
        self.assertEqual(late.refunded_sats, 100000)
        # Done refunds do not hide it: only the status decides.
        self.assertTrue(late.bsv_can_settle)
        self.assertIs(late.with_user(self.manager).action_bsv_mark_settled(), True)

    def test_mark_invalid_sends_the_transaction_to_error(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.process()
        self.assertEqual(invoice.transaction_id.state, "pending")
        self.assertIs(invoice.with_user(self.manager).action_bsv_mark_invalid(), True)
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("invalid", "marked", "error"))
        self.assertEqual(invoice.accepted_by, self.manager)
        self.assertEqual(invoice.transaction_id.state, "error")
        self.assertFalse(invoice.bsv_can_invalidate)
        self.assertTrue(invoice.bsv_can_settle)

    def test_mark_settled_on_a_processing_payment_settles_it(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        invoice.with_user(self.manager)._bsv_decide("settle")
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "marked", "done"))
        self.assertTrue(invoice.output_ids.counted_at_settlement)
        self.assertEqual(invoice.transaction_id.state, "done")

    def test_a_held_payment_cannot_be_marked_invalid(self):
        invoice = self.held_payment()
        self.assertFalse(invoice.bsv_can_invalidate)
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_bsv_mark_invalid()
        with self.assertRaises(UserError):
            invoice.with_user(self.manager)._bsv_decide("invalid")

    def test_a_payment_marked_settled_can_be_marked_invalid_and_its_transaction_stays_done(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        invoice.with_user(self.manager)._bsv_decide("settle")
        self.env.invalidate_all()
        self.assertEqual(invoice.transaction_id.state, "done")
        self.assertTrue(invoice.bsv_can_invalidate)
        invoice.with_user(self.manager)._bsv_decide("invalid")
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.exception), ("invalid", "marked"))
        # Odoo refuses done to error: the money is reversed with Odoo's Refund.
        self.assertEqual(invoice.transaction_id.state, "done")

    def test_a_payment_settled_by_the_chain_cannot_be_marked_invalid(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.assertEqual((invoice.status, invoice.exception), ("settled", "none"))
        self.assertFalse(invoice.bsv_can_invalidate)

    def test_billing_users_decide_and_others_get_odoos_access_error(self):
        invoice = self.late_payment()
        invoice.with_user(self.biller).action_bsv_mark_settled()
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.accepted_by), ("settled", self.biller))
        outsider = new_test_user(self.env, login="bsv_outsider", groups="base.group_user")
        held = self.held_payment()
        as_outsider = held.with_user(outsider)
        for name in ("action_bsv_mark_settled", "action_bsv_mark_invalid"):
            with self.assertRaises(AccessError, msg=name) as caught:
                getattr(as_outsider, name)()
            self.assertNotIn("accounting manager", str(caught.exception))
        for decision in ("settle", "invalid"):
            with self.assertRaises(AccessError, msg=decision):
                as_outsider._bsv_decide(decision)
        self.assertEqual(held.held, "pos_closed")

    def test_the_closed_point_of_sale_refusal_comes_first(self):
        invoice = self.held_payment()
        refusal = UserError("closed")
        with patch.object(type(invoice), "_bsv_refuse_closed_pos_order", side_effect=refusal):
            invoice.status = "expired"
            with self.assertRaises(UserError) as caught:
                invoice.with_user(self.manager).action_bsv_mark_settled()
            self.assertIs(caught.exception, refusal)

    def test_a_decision_is_refused_when_the_status_no_longer_allows_it(self):
        invoice = self.late_payment()
        invoice.with_user(self.manager).action_bsv_mark_settled()
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_bsv_mark_settled()

@tagged("post_install", "-at_install", "payment_bsv")
class TestMarkAsConfirmed(AdminCase):
    """Odoo 20's "Mark as Confirmed" works as in core, and the payment record shows Settled (Marked)."""

    def test_it_marks_the_payment_settled_and_follows_the_processing_path(self):
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(invoices=customer_invoice)
        self.pay(invoice.address, 100000)
        self.run_check()
        tx = invoice.transaction_id
        tx.with_user(self.manager).action_confirm()
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.exception), ("settled", "marked"))
        self.assertEqual((invoice.odoo_target, invoice.held), ("done", "none"))
        self.assertEqual(invoice.accepted_by, self.manager)
        self.assertTrue(invoice.output_ids.counted_at_settlement)
        self.assertTrue(invoice.watching)
        self.assertEqual(tx.state, "done")
        self.assertEqual(tx.state_message, "Manually confirmed by the user.")
        # No dialog, no note: the check keeps the new state.
        self.assertFalse([t for t in self.merchant_alerts(invoice) if "Manually" in t])
        self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "marked", "done"))
        self.assertFalse([t for t in self.merchant_alerts(invoice) if "Manually" in t])

    def test_it_marks_a_processing_payment_settled(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        invoice.transaction_id.action_confirm()
        self.assertEqual((invoice.status, invoice.exception, invoice.odoo_target),
                         ("settled", "marked", "done"))

    def test_it_changes_nothing_on_a_payment_that_is_settled_already(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000, confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual(invoice.status, "settled")
        invoice.transaction_id.with_user(self.manager).action_confirm()
        self.assertEqual((invoice.status, invoice.exception), ("settled", "none"))

    def test_it_releases_a_held_payment(self):
        invoice = self.held_payment()
        invoice.transaction_id.with_user(self.manager).action_confirm()
        self.assertEqual((invoice.status, invoice.held, invoice.odoo_target),
                         ("settled", "none", "done"))
        self.assertEqual(invoice.transaction_id.state, "done")

    def test_a_cancelled_transaction_is_left_alone_as_in_core(self):
        invoice = self.late_payment()
        invoice.transaction_id.with_user(self.manager).action_confirm()
        self.assertEqual(invoice.transaction_id.state, "cancel")
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))

    def test_a_transaction_without_a_payment_record_keeps_odoos_action(self):
        invoice = self.make_payment()
        tx = self.env["payment.transaction"].create({
            "provider_id": self.provider.id,
            "payment_method_id": invoice.transaction_id.payment_method_id.id,
            "amount": 5.0, "currency_id": self.env.company.currency_id.id,
            "partner_id": self.env.user.partner_id.id, "reference": "BSV-NO-RECORD",
        })
        tx.action_confirm()
        self.assertEqual(tx.state, "done")
        self.assertEqual(tx.state_message, "Manually confirmed by the user.")

@tagged("post_install", "-at_install", "payment_bsv")
class TestListAndSearch(AdminCase):

    def test_unusual_means_that_a_payment_may_need_the_merchant(self):
        def payment(**values):
            invoice = self.make_payment()
            invoice.write(values)
            return invoice

        unusual = {
            "invalid": payment(status="invalid"),
            "partial": payment(exception="paid_partial"),
            "over": payment(exception="paid_over"),
            "late": payment(exception="paid_late"),
            "marked": payment(exception="marked", status="settled"),
            "held": payment(held="pos_closed", status="settled"),
            "more money": payment(noted_txids="ab" * 32, status="settled"),
        }
        claimed = payment(status="settled")
        self.env["payment.bsv.refund"].create({
            "invoice_id": claimed.id, "kind": "unbooked", "option": "rate_then", "state": "sent"})
        plain = {
            "new": payment(),
            "settled": payment(status="settled"),
            "open claim": claimed,
        }
        done = payment(status="settled")
        self.env["payment.bsv.refund"].create({
            "invoice_id": done.id, "kind": "unbooked", "option": "rate_then", "state": "done"})
        plain["done claim only"] = done
        found = self.Invoice.search([("unusual", "=", True)])
        for name, invoice in unusual.items():
            self.assertIn(invoice, found, name)
        for name, invoice in plain.items():
            self.assertNotIn(invoice, found, name)

    def test_the_search_view_offers_the_filters_and_fields_of_9_2(self):
        arch = self.Invoice.get_view(view_type="search")["arch"]
        for name in ("unusual", "status_new", "status_processing", "status_settled",
                     "status_expired", "status_invalid", "test", "group_status"):
            self.assertIn('name="%s"' % name, arch)
        for name in ("reference", "document_refs", "address", "output_ids", "refund_ids"):
            self.assertIn('name="%s"' % name, arch)

    def test_search_by_transaction_id_address_refund_id_and_document(self):
        customer_invoice = self.make_customer_invoice()
        invoice = self.late_payment(invoices=customer_invoice)
        other = self.make_payment()
        self.env["payment.bsv.refund"].create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "rate_then", "txid": "ef" * 32})
        txid = invoice.output_ids.txid
        self.assertEqual(self.Invoice.search([("output_ids.txid", "ilike", txid[:10])]), invoice)
        self.assertEqual(self.Invoice.search([("address", "=", other.address)]), other)
        self.assertEqual(self.Invoice.search([("refund_ids.txid", "ilike", "ef" * 8)]), invoice)
        self.assertEqual(
            self.Invoice.search([("document_refs", "ilike", customer_invoice.name)]), invoice)
        self.assertEqual(invoice.document_refs, customer_invoice.name)
        self.assertEqual(self.Invoice.search([("reference", "=", other.reference)]), other)

    def test_test_payments_are_marked_and_filtered(self):
        live = self.make_payment()
        self.assertTrue(live.is_live)
        self.assertFalse(live.is_test)
        live.is_live = False
        self.assertTrue(live.is_test)
        self.assertIn(live, self.Invoice.search([("is_live", "=", False)]))

    def test_amounts_show_in_bsv_with_eight_decimals(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 40000)
        self.run_check()
        # With the currency code; the stored satoshis are unchanged.
        self.assertEqual((invoice.expected_bsv, invoice.received_bsv), ("0.00100000 BSV", "0.00040000 BSV"))
        self.assertEqual((invoice.expected_sats, invoice.received_sats), (100000, 40000))
        for view_type in ("form", "list"):
            arch = invoice.get_view(view_type=view_type)["arch"]
            self.assertIn('name="received_bsv"', arch)

    def test_the_form_buttons_need_the_billing_group_in_the_view(self):
        invoice = self.make_payment()
        for user, shown in ((self.manager, True), (self.biller, True)):
            arch = invoice.with_user(user).get_view(view_type="form")["arch"]
            for name in ("action_bsv_mark_settled", "action_bsv_mark_invalid"):
                self.assertEqual('name="%s"' % name in arch, shown, (user.login, name))
            self.assertNotIn("action_bsv_accept", arch)

    def test_the_output_link_goes_to_the_explorer_only_on_the_main_network(self):
        invoice = self.late_payment()
        output = invoice.output_ids
        self.assertIn('href="https://bananablocks.com/tx/%s"' % output.txid, output.txid_link)
        self.assertIn('target="_blank"', output.txid_link)
        self.assertIn('rel="noreferrer"', output.txid_link)
        invoice.network = "test"
        output.invalidate_recordset()
        self.assertNotIn("href", output.txid_link)
        self.assertIn(output.txid, output.txid_link)

@tagged("post_install", "-at_install", "payment_bsv")
class TestScreens(AdminCase):
    """The list opens plain, the gap advice is in the README only, the transaction form links the payment."""

    def test_the_menu_opens_the_list_action_with_no_grouping_and_no_popup(self):
        menu = self.env.ref("payment_bsv.menu_payment_bsv_invoice")
        action = self.env.ref("payment_bsv.payment_bsv_invoice_action")
        self.assertEqual(menu.action, action)
        self.assertNotIn("group_by", action.context or "")
        self.assertFalse(self.env.ref("payment_bsv.payment_bsv_invoice_open_action", raise_if_not_found=False))
        self.assertNotIn("action_bsv_open_list", dir(self.Invoice))
        self.assertNotIn("bsv_unpaid_run", self.env["payment.provider"]._fields)
        self.assertEqual(self.Invoice._order, "id desc")

    def test_the_provider_form_has_no_gap_banner(self):
        arch = self.env.ref("payment_bsv.payment_provider_form").arch_db
        self.assertNotIn("addresses in a row", arch)
        self.assertNotIn("bsv_unpaid_run", arch)

    def test_no_decision_dialog_model_exists(self):
        self.assertNotIn("payment.bsv.decision", self.env)
        self.assertFalse(self.env["ir.model"].search([("model", "=", "payment.bsv.decision")]))

    def test_the_list_columns_and_badges(self):
        arch = self.Invoice.get_view(view_type="list")["arch"]
        self.assertNotIn("decoration-warning", arch)
        self.assertIn('decoration-success="status == &#39;settled&#39;"', arch.replace("'", "&#39;"))
        for name in ("expected_bsv", "is_test", "unusual", "held"):
            self.assertRegex(arch, r'name="%s"[^>]*optional="hide"' % name)

    def test_the_transaction_speed_shows_the_words_of_the_provider_setting(self):
        field = self.Invoice._fields["speed_policy"]
        self.assertEqual(field.type, "selection")
        self.assertEqual(field.string, "Transaction Speed")
        self.assertEqual(field.selection, self.env["payment.provider"]._fields["bsv_speed_policy"].selection)
        invoice = self.make_payment(speed="2")
        labels = dict(field._description_selection(self.env))
        self.assertEqual(labels[invoice.speed_policy], "Has at least 2 confirmations")
        self.assertEqual(labels["0"], "Is unconfirmed")

    def test_the_confirmations_column_has_room_for_its_label(self):
        arch = self.env.ref("payment_bsv.payment_bsv_invoice_view_form").arch_db
        self.assertRegex(arch, r'name="confirmations"[^>]*width="120px"')

    def test_the_search_groups_by_status_only_as_a_filter(self):
        arch = self.Invoice.get_view(view_type="search")["arch"]
        self.assertIn("group_status", arch)
        self.assertIn("unusual", arch)

    def test_technical_fields_show_in_developer_mode_only(self):
        arch = self.env.ref("payment_bsv.payment_bsv_invoice_view_form").arch_db
        for name in (
                "threshold_sats", "tolerance", "expected_sats", "received_sats", "network",
                "issued_height", "expiry_height", "delayed", "delayed_reason", "vout",
                "first_listed_at", "on_time", "final", "double_spend_state", "block_height", "coinbase",
                "gone", "accepted_by", "accepted_at", "rate"):
            self.assertRegex(arch, r'name="%s"[^>]*groups="base.group_no_one"' % name)
        for name in (
                "reference", "status", "exception", "transaction_id", "provider_id", "address",
                "fiat_amount", "exchange_rate", "rate_source", "rate_time", "expected_bsv", "received_bsv",
                "speed_policy", "invoice_expiration", "monitoring_expiration", "created_at",
                "expires_at", "monitoring_ends_at", "settled_at", "txid_link", "sats",
                "confirmations"):
            self.assertNotRegex(arch, r'name="%s"[^>]*groups="base.group_no_one"' % name)

    def test_the_transaction_form_shows_the_status_with_its_exception_and_the_link(self):
        invoice = self.late_payment()
        tx = invoice.transaction_id
        self.assertEqual(tx.bsv_invoice_id, invoice)
        self.assertEqual(tx.bsv_status, "Expired (Paid late)")
        fresh = self.make_payment()
        self.assertEqual(fresh.transaction_id.bsv_status, "New")
        arch = self.env["payment.transaction"].get_view(
            self.env.ref("payment.payment_transaction_form").id)["arch"]
        for name in ("bsv_invoice_id", "bsv_status"):
            self.assertIn('name="%s"' % name, arch)
        other = self.env["payment.transaction"].search([("provider_code", "!=", "bsv")], limit=1)
        if other:
            self.assertFalse(other.bsv_invoice_id)
            self.assertFalse(other.bsv_status)

@tagged("post_install", "-at_install", "payment_bsv")
class TestExport(AdminCase):

    def add_output(self, invoice, txid, vout=0, sats=1000, **values):
        values.setdefault("counted", True)
        values.setdefault("on_time", True)
        values.setdefault("first_listed_at", fields.Datetime.now())
        return self.Output.create(dict(
            values, invoice_id=invoice.id, txid=txid, vout=vout, sats=sats))

    def build(self):
        self.plain_new = self.make_payment()
        self.plain_expired = self.make_payment()
        self.plain_expired.status = "expired"
        self.two_outputs = self.make_payment(invoices=self.make_customer_invoice())
        self.two_outputs.write({"status": "settled", "received_sats": 3000, "rate": "10000.125"})
        self.add_output(self.two_outputs, "11" * 32, 0, 1000, confirmations=7, block_height=100)
        self.add_output(self.two_outputs, "22" * 32, 1, 2000, confirmations=0)
        self.add_output(self.two_outputs, "33" * 32, 0, 500, counted=False)
        self.marked = self.make_payment()
        self.marked.write({"status": "settled", "exception": "marked"})
        self.partial = self.make_payment()
        self.partial.write({"status": "expired", "exception": "paid_partial", "received_sats": 400})
        self.add_output(self.partial, "44" * 32, 0, 400, on_time=False)
        self.env["payment.bsv.refund"].create({
            "invoice_id": self.partial.id, "kind": "unbooked", "option": "rate_then",
            "txid": "55" * 32})

    def rows(self, wizard):
        data = list(csv.reader(io.StringIO(wizard._csv().decode("utf-8"))))
        return data[0], data[1:]

    def test_text_a_spreadsheet_would_run_is_quoted(self):
        self.build()
        self.partial.transaction_id.sudo().with_context(payment_safe_write=True).reference = '=HYPERLINK("http://x","open")'
        _header, rows = self.rows(self.env["payment.bsv.export"].create({}))
        references = [row[1] for row in rows]
        self.assertIn("'=HYPERLINK(" + chr(34) + "http://x" + chr(34) + "," + chr(34) + "open" + chr(34) + ")", references)
        for row in rows:
            self.assertNotIn(row[1][:1], "=+-@")

    def test_dropped_outputs_are_not_exported(self):
        conflicted = self.make_payment()
        conflicted.write({"status": "expired", "exception": "none"})
        self.add_output(conflicted, "66" * 32, 0, 100000, double_spend_state="conflict", confirmations=0)
        gone_only = self.make_payment()
        gone_only.write({"status": "expired", "exception": "none"})
        self.add_output(gone_only, "77" * 32, 0, 100000, gone=True)
        mixed = self.make_payment()
        mixed.write({"status": "settled", "received_sats": 1000})
        self.add_output(mixed, "88" * 32, 0, 1000, confirmations=1)
        self.add_output(mixed, "99" * 32, 0, 2000, gone=True)
        _header, rows = self.rows(self.env["payment.bsv.export"].create({}))
        references = [row[1] for row in rows]
        self.assertNotIn(conflicted.reference, references)
        self.assertNotIn(gone_only.reference, references)
        txids = [row[COLUMNS.index("TransactionId")] for row in rows]
        self.assertNotIn("66" * 32, txids)
        self.assertNotIn("77" * 32, txids)
        self.assertIn("88" * 32, txids)
        self.assertNotIn("99" * 32, txids)

    def test_the_columns_and_the_rows(self):
        self.build()
        header, rows = self.rows(self.env["payment.bsv.export"].create({}))
        self.assertEqual(header, [
            "Date", "InvoiceId", "OrderId", "Category", "PaymentMethodId", "Confirmed", "Address",
            "PaymentCurrency", "PaymentAmount", "PaymentMethodFee", "LightningAddress",
            "InvoiceCurrency", "InvoiceCurrencyAmount", "Rate", "TransactionId", "InvoiceStatus",
            "InvoiceExceptionStatus"])
        self.assertEqual(header, COLUMNS)
        self.assertEqual(len(rows), 4, "two outputs, one without outputs, one partial")
        for row in rows:
            self.assertEqual(len(row), len(header))
        by_reference = {}
        for row in rows:
            by_reference.setdefault(row[1], []).append(dict(zip(header, row)))
        self.assertNotIn(self.plain_new.reference, by_reference)
        self.assertNotIn(self.plain_expired.reference, by_reference)
        two = by_reference[self.two_outputs.reference]
        self.assertEqual([r["TransactionId"] for r in two], ["11" * 32, "22" * 32])
        self.assertEqual(two[0]["Category"], "On-Chain")
        self.assertEqual(two[0]["PaymentMethodId"], "BSV-CHAIN")
        self.assertEqual(two[0]["PaymentCurrency"], "BSV")
        # Amounts in BSV with 8 decimals, the invoice currency at the invoice rate.
        self.assertEqual(two[0]["PaymentAmount"], "0.00001000")
        self.assertEqual(two[1]["PaymentAmount"], "0.00002000")
        self.assertEqual(two[0]["PaymentMethodFee"], "0")
        self.assertEqual(two[0]["LightningAddress"], "")
        self.assertEqual(two[0]["InvoiceCurrency"], self.env.company.currency_id.name)
        self.assertEqual(two[0]["InvoiceCurrencyAmount"], "0.10")
        self.assertEqual(two[1]["InvoiceCurrencyAmount"], "0.20")
        self.assertEqual(two[0]["Rate"], "10000.12")
        # Seven confirmations meet the setting, none does not.
        self.assertEqual((two[0]["Confirmed"], two[1]["Confirmed"]), ("true", "false"))
        # Status names, not the stored keys.
        self.assertEqual(two[0]["InvoiceStatus"], "Settled")
        self.assertEqual(two[0]["InvoiceExceptionStatus"], "")
        self.assertEqual(two[0]["Address"], self.two_outputs.address)
        self.assertEqual(two[0]["OrderId"], self.two_outputs.document_refs)
        self.assertRegex(two[0]["Date"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        marked = by_reference[self.marked.reference]
        self.assertEqual(len(marked), 1)
        self.assertEqual((marked[0]["TransactionId"], marked[0]["InvoiceExceptionStatus"]), ("", "Marked"))
        self.assertEqual((marked[0]["PaymentAmount"], marked[0]["Confirmed"]), ("", ""))
        self.assertEqual(marked[0]["Address"], self.marked.address)
        partial = by_reference[self.partial.reference][0]
        self.assertEqual((partial["InvoiceExceptionStatus"], partial["TransactionId"]), ("PaidPartial", "44" * 32))
        self.assertEqual(partial["PaymentAmount"], "0.00000400")
        # The refund transaction is not a payment and has no column.
        self.assertNotIn("55" * 32, [value for row in rows for value in row])

    def test_test_mode_payments_are_exported(self):
        self.build()
        test_payment = self.make_payment("test")
        test_payment.write({"status": "settled", "received_sats": 1000})
        self.add_output(test_payment, "aa" * 32, 0, 1000, confirmations=1)
        self.assertFalse(test_payment.is_live)
        _header, rows = self.rows(self.env["payment.bsv.export"].create({}))
        self.assertEqual(len(rows), 5)
        self.assertIn(test_payment.reference, [row[1] for row in rows])
        self.assertIn("aa" * 32, [row[COLUMNS.index("TransactionId")] for row in rows])

    def test_the_date_is_in_the_time_zone_of_the_user(self):
        self.build()
        self.two_outputs.write({"created_at": "2026-07-01 10:00:00"})
        export = self.env["payment.bsv.export"].with_context(tz="Europe/Brussels").create({})
        header, rows = self.rows(export)
        dates = {row[1]: row[0] for row in rows}
        self.assertEqual(dates[self.two_outputs.reference], "2026-07-01 12:00:00")

    def test_the_date_and_provider_filters(self):
        self.build()
        today = fields.Date.context_today(self.env.user)
        later = fields.Date.add(today, days=2)
        _header, rows = self.rows(self.env["payment.bsv.export"].create({"date_from": later}))
        self.assertFalse(rows)
        _header, rows = self.rows(self.env["payment.bsv.export"].create(
            {"date_from": today, "date_to": today}))
        self.assertEqual(len(rows), 4)
        _header, rows = self.rows(self.env["payment.bsv.export"].create(
            {"provider_ids": [(6, 0, self.provider.ids)]}))
        self.assertEqual(len(rows), 4)

    def test_an_accounting_user_without_the_export_right_can_export(self):
        self.build()
        wizard = self.env["payment.bsv.export"].with_user(self.biller).create({})
        action = wizard.action_export()
        self.assertIn("field=data", action["url"])
        content = wizard.data.content.decode("utf-8")
        self.assertTrue(content.startswith("Date,InvoiceId,OrderId,"))
        self.assertRegex(wizard.filename, r"^bsv-payments-\d{8}\.csv$")
        self.assertEqual(len(list(csv.reader(io.StringIO(content)))), 5)

@tagged("post_install", "-at_install", "payment_bsv")
class TestProviderScreens(HandoutCase):
    """The provider form is the only setup screen."""

    def test_no_test_payment(self):
        self.assertFalse(hasattr(self.provider, "action_bsv_test_payment"))
        self.assertNotIn("payment.bsv.test.payment", self.env)
        self.assertNotIn("payment.bsv.test.connection", self.env)
        arch = self.provider.get_view(view_type="form")["arch"]
        self.assertNotIn("action_bsv_test_payment", arch)

    def test_no_bitcoin_sv_menu_under_configuration_and_no_key_or_service_screens(self):
        for xmlid in ("menu_payment_bsv_config", "menu_payment_bsv_key", "menu_payment_bsv_service",
                      "payment_bsv_key_action", "payment_bsv_service_action",
                      "payment_bsv_key_view_form", "payment_bsv_service_view_form"):
            self.assertFalse(self.env.ref("payment_bsv.%s" % xmlid, raise_if_not_found=False), xmlid)
        for xmlid in ("menu_payment_bsv_invoice", "menu_payment_bsv_refund"):
            self.assertTrue(self.env.ref("payment_bsv.%s" % xmlid), xmlid)

    def test_the_key_and_service_rows_stay_as_internal_data(self):
        self.assertTrue(self.env["payment.bsv.service"].search_count([]))
        self.assertTrue(self.key.exists())
        with self.assertRaises(ValidationError):
            self.key.write({"next_index": -1})
        with self.assertRaises(ValidationError):
            self.key.write({"xpub": XPUB0["extended_key"]})
