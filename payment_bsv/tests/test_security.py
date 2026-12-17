"""Who can read and do what: keys, logs, buttons and public routes."""

import logging

from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, tagged
from odoo.tests.common import new_test_user

from .test_admin import AdminCase
from .test_key_setup import XPUB0
from .test_page import PageCase


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
        except Exception:  # noqa: BLE001 - a broken log call is not what this test looks for
            self.lines.append(str(record.msg))


@tagged("post_install", "-at_install", "payment_bsv")
class TestKeyProtection(AdminCase):

    def setUp(self):
        super().setUp()
        self.key = self.key_for("main")[0]
        self.provider.bsv_key_id = self.key

    def test_the_xpub_is_unreadable_for_an_account_manager(self):
        with self.assertRaises(AccessError):
            self.key.with_user(self.manager).read(["xpub"])
        with self.assertRaises(AccessError):
            self.key.with_user(self.manager).xpub  # noqa: B018 - the read is the test
        with self.assertRaises(AccessError):
            self.provider.with_user(self.manager).bsv_key_id.xpub  # noqa: B018

    def test_the_xpub_is_unreadable_for_an_invoicing_user_too(self):
        with self.assertRaises(AccessError):
            self.key.with_user(self.biller).read(["xpub"])

    def test_the_xpub_field_is_masked_in_the_form_and_group_limited(self):
        field = self.env["payment.bsv.key"]._fields["xpub"]
        self.assertEqual(field.groups, "base.group_system")
        arch = self.env["payment.bsv.key.setup"].get_view(view_type="form")["arch"]
        self.assertIn('password="True"', arch.replace("'", '"'))

    def test_logs_carry_no_key(self):
        handler = _Capture()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        module_logger = logging.getLogger("odoo.addons.payment_bsv")
        module_level = module_logger.level
        module_logger.setLevel(logging.DEBUG)
        try:
            invoice = self.make_payment()
            self.pay(invoice.address, 40000)
            self.run_check()
            self.run_check(16 * 60)
            invoice.with_user(self.manager)._bsv_decide("settle")
            try:
                self.provider.action_bsv_test_connection()
            except UserError:
                pass  # the result does not matter here, only what the log carries
        finally:
            root_logger.removeHandler(handler)
            module_logger.setLevel(module_level)
        self.assertTrue(handler.lines, "the capture saw nothing")
        text = "\n".join(handler.lines)
        self.assertNotIn(XPUB0["extended_key"], text)
        self.assertNotIn(self.key.xpub[:20], text)
        for line in handler.lines:
            self.assertNotRegex(line, r"[xt]pub[1-9A-HJ-NP-Za-km-z]{50,}")


@tagged("post_install", "-at_install", "payment_bsv")
class TestButtonRights(AdminCase):

    def test_an_account_manager_who_is_not_an_administrator_can_use_every_button(self):
        self.assertFalse(self.manager.has_group("base.group_system"))
        # Mark settled on an expired payment that was paid late.
        late = self.late_payment()
        late.with_user(self.manager).action_bsv_mark_settled()
        self.assertEqual(late.transaction_id.state, "done")
        # Mark invalid.
        payment = self.make_payment()
        self.pay(payment.address, 100000)
        self.run_check()
        self.process()
        payment.with_user(self.manager).action_bsv_mark_invalid()
        self.assertEqual(payment.transaction_id.state, "error")
        # Odoo's "Mark as Confirmed".
        another = self.make_payment()
        self.pay(another.address, 100000)
        self.run_check()
        another.transaction_id.with_user(self.manager).action_confirm()
        self.assertEqual(another.transaction_id.state, "done")
        # Test Connection is for administrators only.
        with self.assertRaises(AccessError):
            self.provider.with_user(self.manager).action_bsv_test_connection()

    def test_a_billing_user_can_search_payments_by_order_or_invoice_without_point_of_sale_rights(self):
        # Where Point of Sale is installed only its users read its orders: the search must not need that.
        customer_invoice = self.make_customer_invoice()
        invoice = self.make_payment(invoices=customer_invoice)
        if "pos_order_id" in self.env["payment.transaction"]._fields:
            self.assertFalse(self.biller.has_group("point_of_sale.group_pos_user"))
        found = self.env["payment.bsv.invoice"].with_user(self.biller).search(
            [("document_refs", "ilike", customer_invoice.name)])
        self.assertEqual(found, invoice)
        self.assertFalse(self.env["payment.bsv.invoice"].with_user(self.biller).search(
            [("document_refs", "ilike", "no such document")]))

    def test_the_buttons_are_limited_to_the_billing_group_in_the_view(self):
        arch = self.env["payment.bsv.invoice"].with_user(self.biller).get_view(view_type="form")["arch"]
        for name in ("action_bsv_mark_settled", "action_bsv_mark_invalid", "action_bsv_refund"):
            self.assertIn(name, arch)
        self.assertNotIn("account.group_account_manager", arch)

    def test_stored_data_cannot_be_edited_in_the_forms(self):
        for model, editable in (("payment.bsv.invoice", set()), ("payment.bsv.refund", set())):
            env = self.env[model].with_user(self.manager)
            fields_info = env.fields_get(attributes=["readonly"])
            for name, field in self.env[model]._fields.items():
                if field._module != "payment_bsv" or not field.store or name in editable:
                    continue
                self.assertTrue(fields_info[name]["readonly"], (model, name))
        self.assertIn('create="0"', self.env["payment.bsv.refund"].with_user(
            self.manager).get_view(view_type="form")["arch"])

    def test_payments_and_refunds_are_never_created_or_deleted_from_the_lists(self):
        # No New, Delete or Duplicate button.
        for model in ("payment.bsv.invoice", "payment.bsv.refund"):
            for view_type in ("list", "form"):
                arch = self.env[model].get_view(view_type=view_type)["arch"]
                self.assertIn('create="0"', arch, (model, view_type))
                self.assertIn('delete="0"', arch, (model, view_type))
        self.assertEqual(self.env.ref("payment_bsv.payment_bsv_refund_action").name, "BSV Refunds")
        self.assertEqual(self.env.ref("payment_bsv.menu_payment_bsv_refund").name, "BSV Refunds")

    def test_the_form_shows_the_rate_in_the_invoice_currency(self):
        arch = self.env.ref("payment_bsv.payment_bsv_invoice_view_form").arch_db
        self.assertIn('<field name="exchange_rate"/>', arch)
        self.assertIn('<field name="rate" groups="base.group_no_one"/>', arch)
        field = self.env["payment.bsv.invoice"]._fields["exchange_rate"]
        self.assertEqual((field.type, field.currency_field, field.store), ("monetary", "currency_id", False))

    def test_the_technical_models_are_closed_to_accounting_users(self):
        for name in ("payment.bsv.key", "payment.bsv.header", "payment.bsv.chain",
                     "payment.bsv.service", "payment.bsv.rate"):
            for user in (self.manager, self.biller):
                with self.assertRaises(AccessError, msg=(name, user.login)):
                    self.env[name].with_user(user).search([])

    def test_an_invoicing_user_reads_payments_but_cannot_write_them(self):
        invoice = self.make_payment()
        as_biller = invoice.with_user(self.biller)
        self.assertEqual(as_biller.status, "new")
        with self.assertRaises(AccessError):
            as_biller.write({"status": "settled"})
        with self.assertRaises(AccessError):
            invoice.with_user(self.manager).write({"delayed": True})
        invoice.with_user(self.manager).message_post(body="A note")

    def test_an_account_manager_cannot_change_where_the_money_goes(self):
        invoice = self.make_payment()
        address, threshold = invoice.address, invoice.threshold_sats
        as_manager = invoice.with_user(self.manager)
        for values in ({"address": "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"}, {"threshold_sats": 1},
                       {"expected_sats": 1}, {"received_sats": 1e8}, {"tolerance": 99},
                       {"key_id": False}, {"status": "settled"}):
            with self.assertRaises(AccessError, msg=values):
                as_manager.write(values)
        invoice.invalidate_recordset()
        self.assertEqual((invoice.address, invoice.threshold_sats), (address, threshold))

    def test_a_claim_cannot_be_created_or_changed_by_hand(self):
        invoice = self.make_payment()
        with self.assertRaises(AccessError):
            self.env["payment.bsv.refund"].with_user(self.manager).create({
                "invoice_id": invoice.id, "kind": "unbooked", "option": "custom", "sats_due": 5})
        claim = self.env["payment.bsv.refund"].sudo().create({
            "invoice_id": invoice.id, "kind": "unbooked", "option": "overpaid", "sats_due": 5})
        as_manager = claim.with_user(self.manager)
        for values in ({"refund_address": "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"}, {"sats_due": 9},
                       {"name": "other"}, {"state": "done"}, {"access_token": "x"},
                       {"txid": "ab" * 32}):
            with self.assertRaises(AccessError, msg=values):
                as_manager.write(values)

    def test_the_dialogs_do_not_show_a_payment_of_another_company(self):
        invoice = self.make_payment()
        other = self.env["res.company"].create({"name": "Other company"})
        user = new_test_user(
            self.env, login="bsv_other2", groups="base.group_user,account.group_account_manager",
            company_id=other.id, company_ids=[(6, 0, other.ids)])
        with self.assertRaises(AccessError):
            invoice.with_user(user).action_bsv_mark_invalid()
        with self.assertRaises(AccessError):
            self.env["payment.bsv.refund.dialog"].with_user(user).create(
                {"invoice_id": invoice.id})

    def test_the_wizards_follow_the_access_table(self):
        self.env["payment.bsv.export"].with_user(self.biller).create({})
        for name in ("payment.bsv.key.setup",):
            for user in (self.manager, self.biller):
                with self.assertRaises(AccessError, msg=(name, user.login)):
                    self.env[name].with_user(user).create({})

    def test_each_user_reaches_only_their_own_export_and_refund_dialog(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        export = self.env["payment.bsv.export"].with_user(self.biller).create({})
        export.action_export()
        self.assertIn(invoice.reference, export.data.content.decode("utf-8"))
        dialog = self.env["payment.bsv.refund.dialog"].with_user(self.manager).create(
            {"invoice_id": invoice.id})
        dialog.read(["option"])
        # Another billing user cannot read the file or the dialog, by id or by search.
        with self.assertRaises(AccessError):
            export.with_user(self.manager).read(["data"])
        with self.assertRaises(AccessError):
            dialog.with_user(self.biller).read(["option"])
        self.assertFalse(self.env["payment.bsv.export"].with_user(self.manager).search(
            [("id", "=", export.id)]))
        self.assertFalse(self.env["payment.bsv.refund.dialog"].with_user(self.biller).search(
            [("id", "=", dialog.id)]))

    def test_a_billing_user_exports_without_the_provider_filter(self):
        invoice = self.make_payment()
        self.pay(invoice.address, 100000)
        self.run_check()
        export = self.env["payment.bsv.export"]
        arch = export.with_user(self.biller).get_views([(False, "form")])["views"]["form"]["arch"]
        self.assertNotIn("provider_ids", arch)
        admin_arch = export.get_views([(False, "form")])["views"]["form"]["arch"]
        self.assertIn("provider_ids", admin_arch)
        wizard = export.with_user(self.biller).create({})
        wizard.action_export()
        self.assertIn(invoice.reference, wizard.data.content.decode("utf-8"))

    def test_a_payment_of_another_company_is_hidden(self):
        invoice = self.make_payment()
        other = self.env["res.company"].create({"name": "Other company"})
        user = new_test_user(
            self.env, login="bsv_other", groups="base.group_user,account.group_account_manager",
            company_id=other.id, company_ids=[(6, 0, other.ids)])
        self.assertFalse(self.env["payment.bsv.invoice"].with_user(user).search([("id", "=", invoice.id)]))


@tagged("post_install", "-at_install", "payment_bsv")
class TestPublicRoutes(HttpCase):
    """Every public route of the module refuses a missing or wrong access token."""

    def bsv_routes(self):
        routes = []
        for rule in self.env["ir.http"].routing_map().iter_rules():
            if rule.rule.startswith("/payment/bsv"):
                routes.append(rule)
        return routes

    def test_no_route_answers_with_a_bad_token(self):
        routes = self.bsv_routes()
        for rule in routes:
            url = rule.rule
            for argument in rule.arguments:
                url = url.replace("<int:%s>" % argument, "999999999").replace(
                    "<%s>" % argument, "999999999")
            if "<" in url:
                continue
            for suffix in ("", "?access_token=wrong"):
                response = self.url_open(url + suffix, allow_redirects=False)
                self.assertNotEqual(response.status_code, 200, (url, suffix))


@tagged("post_install", "-at_install", "payment_bsv")
class TestPublicPages(PageCase):
    """The payment page, its status answer and the claim page, as a visitor who is not logged in."""

    def test_the_status_poll_works_for_the_public_user(self):
        invoice = self.open_payment()
        self.assertFalse(self.opener.cookies.get("session_id") and self.opener.cookies.get("uid"))
        answer = self.poll(invoice, version="x")
        self.assertEqual((answer["status"], answer["exception"]), ("new", "none"))
        self.assertIn(invoice.address, answer["pay"])

    def test_the_payment_routes_answer_get_only(self):
        invoice = self.open_payment()
        tx = invoice.transaction_id
        for path in ("/payment/bsv/pay/%s" % tx.id, "/payment/bsv/status/%s" % tx.id):
            response = self.url_open("%s?access_token=%s" % (path, self.token(tx)),
                                     data={"x": "1"}, allow_redirects=False)
            self.assertNotEqual(response.status_code, 200, path)
            self.assertIn(response.status_code, (400, 404, 405), path)

    def test_a_token_is_bound_to_the_reference_and_the_id(self):
        invoice = self.open_payment()
        _tx2, other = self.handed_out()
        tx, other_tx = invoice.transaction_id, other.transaction_id
        good = self.token(tx)
        for path in ("pay", "status"):
            for token in (self.token(other_tx), good[:-1], good[:-1] + ("0" if good[-1] != "0" else "1"),
                          good.upper(), good + "0"):
                self.get("/payment/bsv/%s/%s?access_token=%s" % (path, tx.id, token), status=404)
            self.get("/payment/bsv/%s/%s?access_token=%s" % (path, tx.id, good))

    def test_the_pages_never_show_the_key_or_an_internal_note(self):
        invoice = self.open_payment()
        invoice.write({"delayed": True, "delayed_reason": "internal reason text"})
        response, _doc = self.page(invoice)
        poll = self.get(self.status_path(invoice, "x")).text
        for text in (response.text, poll):
            self.assertNotIn(self.key.xpub[:30], text)
            self.assertNotIn("internal reason text", text)
            self.assertNotRegex(text, r"[xt]pub[1-9A-HJ-NP-Za-km-z]{50,}")

    def test_a_logged_in_stranger_has_no_more_rights_than_the_public(self):
        invoice = self.open_payment()
        tx = invoice.transaction_id
        new_test_user(self.env, login="bsv_stranger", groups="base.group_portal")
        self.env.flush_all()
        self.authenticate("bsv_stranger", "bsv_stranger")
        self.get("/payment/bsv/pay/%s?access_token=wrong" % tx.id, status=404)
        self.get("/payment/bsv/status/%s" % tx.id, status=404)
        self.get(self.pay_path(invoice))
