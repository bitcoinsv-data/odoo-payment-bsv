import ast
import re
import struct
from pathlib import Path

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from .test_lifecycle_flows import ChannelCase

MODULE = Path(__file__).resolve().parent.parent


@tagged("post_install", "-at_install", "payment_bsv")
class TestInstall(TransactionCase):

    def test_provider_and_method(self):
        provider = self.env.ref("payment_bsv.payment_provider_bsv")
        self.assertEqual(provider.code, "bsv")
        self.assertEqual(provider.name, "Bitcoin SV")
        self.assertEqual(provider.bsv_speed_policy, "1")
        self.assertEqual(provider.bsv_invoice_expiration, 15)
        self.assertEqual(provider.bsv_monitoring_expiration, 1440)
        self.assertEqual(provider.support_refund, "partial")
        self.assertFalse(provider.is_published)
        self.assertEqual(provider.redirect_form_view_id, self.env.ref("payment_bsv.redirect_form"))
        method = self.env.ref("payment_bsv.payment_method_bsv")
        self.assertEqual(method.code, "bsv")
        self.assertEqual(method.provider_id, provider)
        self.assertEqual(method.support_refund, "partial")
        self.assertTrue(method.active)
        self.assertEqual(provider._get_default_payment_method_codes(), {"bsv"})
        # Changes made to the method in the database stay when the module is updated.
        data = self.env["ir.model.data"].search(
            [("module", "=", "payment_bsv"), ("name", "=", "payment_method_bsv")])
        self.assertTrue(data.noupdate)

    def test_cron_chain_and_services(self):
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        self.assertTrue(cron.active)
        self.assertEqual(cron.model_id.model, "payment.bsv.invoice")
        chains = self.env["payment.bsv.chain"].search([])
        self.assertEqual(sorted(chains.mapped("network")), ["main", "test"])
        services = self.env["payment.bsv.service"].search([])
        self.assertEqual(len(services), 8)
        self.assertEqual(self.env.ref("payment_bsv.service_bb_main").budget_per_min, 180)
        self.assertEqual(self.env.ref("payment_bsv.service_bitails_main").budget_per_day, 800)
        # The documented limits: WhatsOnChain 1 call a second without a key, Bitails 10.
        for code, per_sec in (("woc_main", 1), ("woc_test", 1), ("bitails_main", 10),
                              ("bitails_test", 10), ("bb_main", 0)):
            self.assertEqual(self.env.ref("payment_bsv.service_" + code).budget_per_sec, per_sec, code)

    def test_no_mail_templates_and_the_refund_sequence(self):
        self.assertFalse(self.env["mail.template"].search([("model", "=", "payment.bsv.invoice")]))
        self.assertRegex(
            self.env["ir.sequence"].next_by_code("payment_bsv.refund"), r"^BSVR-\d{5}$")

    def test_documents_helper(self):
        provider = self.env.ref("payment_bsv.payment_provider_bsv")
        method = self.env.ref("payment_bsv.payment_method_bsv")
        tx = self.env["payment.transaction"].create({
            "provider_id": provider.id,
            "payment_method_id": method.id,
            "amount": 10.0,
            "currency_id": self.env.company.currency_id.id,
            "partner_id": self.env.user.partner_id.id,
            "reference": "BSV-TEST-1",
        })
        sale_orders, invoices, pos_order = tx._bsv_documents()
        self.assertFalse(sale_orders)
        self.assertFalse(invoices)
        self.assertFalse(pos_order)
        self.assertEqual(
            "sale_order_ids" in tx._fields,
            "sale" in self.env["ir.module.module"].search([("state", "=", "installed")]).mapped("name"),
        )
        self.assertEqual(
            "pos_order_id" in tx._fields,
            "pos_online_payment" in self.env["ir.module.module"].search(
                [("state", "=", "installed")]).mapped("name"),
        )

    def test_key_refuses_private_keys(self):
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.env["payment.bsv.key"].create({"xpub": "xprv" + "9" * 107})

    def test_enable_needs_confirmed_key(self):
        from odoo.exceptions import ValidationError
        provider = self.env.ref("payment_bsv.payment_provider_bsv")
        with self.assertRaises(ValidationError):
            provider.is_published = True


@tagged("post_install", "-at_install", "payment_bsv")
class TestStoreFiles(TransactionCase):

    def png_size(self, path):
        data = (MODULE / path).read_bytes()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", path)
        return struct.unpack(">II", data[16:24])

    def test_images(self):
        self.assertEqual(self.png_size("static/description/icon.png"), (128, 128))
        self.assertEqual(self.png_size("static/img/bsv.png"), (64, 64))
        method = self.env.ref("payment_bsv.payment_method_bsv")
        self.assertTrue(method.image)

    def test_the_cover_and_the_screenshots(self):
        manifest = ast.literal_eval((MODULE / "__manifest__.py").read_text(encoding="utf-8"))
        self.assertEqual(manifest["images"], ["static/description/bsv_cover.gif"])
        cover = (MODULE / "static/description/bsv_cover.gif").read_bytes()
        self.assertEqual(cover[:6], b"GIF89a")
        self.assertEqual(struct.unpack("<HH", cover[6:10]), (1120, 560))
        page = (MODULE / "static/description/index.html").read_text(encoding="utf-8")
        names = re.findall(r'<img src="([^"]+)"', page)
        self.assertEqual(names, ["bsv_screenshot.png", "checkout.png", "provider_settings.png", "payment_details.png"])
        for name in names:
            self.assertEqual(self.png_size("static/description/" + name), (1280, 800), name)

    def test_store_page_has_no_outside_links_and_the_required_sections(self):
        page = (MODULE / "static/description/index.html").read_text(encoding="utf-8")
        self.assertFalse(re.findall(r"(?:href|src)\s*=\s*[\"']?(?:https?:)?//", page, re.I))
        self.assertNotIn("<script", page.lower())
        for title in ("Features", "Requirements", "Statuses", "Refunds", "Outside services and your data",
                      "Key safety", "Troubleshooting"):
            self.assertIn(title, page)

    def test_store_page_has_no_consent_ip_or_table_of_services(self):
        page = (MODULE / "static/description/index.html").read_text(encoding="utf-8").lower()
        for text in ("consent", "ip address", "retention"):
            self.assertNotIn(text, page)
        self.assertNotIn("@", page)
        self.assertIn("github issues in the bitcoinsv-data/odoo-payment-bsv repository", page)
        self.assertNotIn("alert", page)

    def test_the_manifest_explains_the_outside_services_a_website_and_no_support_address(self):
        manifest = ast.literal_eval((MODULE / "__manifest__.py").read_text(encoding="utf-8"))
        # The outside services and the data each one receives: the note on the provider form,
        # whose items the store page also lists.
        view = (MODULE / "views/payment_provider_views.xml").read_text(encoding="utf-8")
        note = view[view.index('name="bsv_privacy_note"'):]
        note = note[:note.index("</div>")]
        intro = re.search(r"<p[^>]*>(.*?)</p>", note).group(1)
        items = re.findall(r"<li>(.*?)</li>", note)
        self.assertEqual(len(items), 3)
        self.assertEqual(manifest["description"], intro + "\n\n" + "".join("- " + item + "\n" for item in items))
        page = (MODULE / "static/description/index.html").read_text(encoding="utf-8")
        for item in items:
            self.assertIn("<li>" + item + "</li>", page)
        module = self.env["ir.module.module"].search([("name", "=", "payment_bsv")])
        self.assertEqual(module.description, manifest["description"])
        # The store page stays the page Odoo shows for the module.
        self.assertIn("Outside services and your data", module.description_html)
        self.assertEqual(manifest["website"], "https://github.com/bitcoinsv-data/odoo-payment-bsv")
        self.assertNotIn("support", manifest)

    def test_the_licence_file_holds_the_whole_lgpl_and_the_gpl(self):
        licence = MODULE.parent / "LICENSE"
        if not licence.is_file():
            self.skipTest("Only the module folder is present.")
        text = licence.read_text(encoding="utf-8")
        lgpl_end = text.index("choose that version for the" + chr(10) + "Library.")
        self.assertIn("GNU GENERAL PUBLIC LICENSE", text[lgpl_end:])

    def test_licence_notices_ship_with_the_module(self):
        notice = (MODULE / "LICENSE-BTCPAY.txt").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2017-2023 btcpayserver", notice)
        doc_notice = (MODULE / "LICENSE-BTCPAY-DOC.txt").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2017-2019 BTCPayServer", doc_notice)
        translator_notice = (MODULE / "LICENSE-BTCPAY-TRANSLATOR.txt").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2024 BTCPayTranslator", translator_notice)
        self.assertTrue((MODULE / "bsv_core/_vendor/COPYING").is_file())

    def test_the_lgpl_ships_with_the_module(self):
        text = (MODULE / "LICENSE").read_text(encoding="utf-8")
        self.assertEqual(text.split(chr(10), 1)[0].strip(), "GNU LESSER GENERAL PUBLIC LICENSE")
        lgpl_end = text.index("choose that version for the" + chr(10) + "Library.")
        self.assertIn("GNU GENERAL PUBLIC LICENSE", text[lgpl_end:])
        root = MODULE.parent / "LICENSE"
        if root.is_file():
            self.assertEqual(text, root.read_text(encoding="utf-8"))


@tagged("post_install", "-at_install", "payment_bsv")
class TestInvoicingOnlyDatabase(ChannelCase):
    """Only `account_payment` is needed: hand-out, check and the buttons run on an invoice."""

    def test_hand_out_check_and_buttons_on_an_invoice(self):
        move, tx, invoice = self.customer_invoice_payment()
        self.assertEqual((invoice.status, tx.state), ("new", "draft"))
        self.assertTrue(invoice.address)
        self.assertEqual(tx._bsv_documents()[1], move)
        self.walk_to_settled(invoice)
        self.assertEqual((invoice.status, tx.state), ("settled", "done"))
        self.assertTrue(tx.payment_id)
        manager = new_test_user(
            self.env, login="bsv_install_manager",
            groups="base.group_user,account.group_account_manager")
        as_manager = invoice.with_user(manager)
        self.assertFalse(as_manager.bsv_can_invalidate)
        with self.assertRaises(UserError):
            as_manager.action_bsv_mark_invalid()
        # Mark settled is not offered on a Settled payment, so a second payment goes through it.
        _move, tx, invoice = self.customer_invoice_payment()
        self.pay_in_full(invoice)
        self.run_check()
        self.process()
        self.assertEqual(invoice.status, "processing")
        as_manager = invoice.with_user(manager)
        as_manager._bsv_decide("settle")
        self.env.invalidate_all()
        self.assertEqual((invoice.status, tx.state), ("settled", "done"))
        # A payment marked settled can still be marked invalid.
        self.assertTrue(as_manager.bsv_can_invalidate)
        # A payment that is not settled can be marked invalid.
        _move, tx, invoice = self.customer_invoice_payment()
        self.pay_in_full(invoice)
        self.run_check()
        self.process()
        as_manager = invoice.with_user(manager)
        self.assertTrue(as_manager.bsv_can_invalidate)
        as_manager.action_bsv_mark_invalid()
        self.env.invalidate_all()
        self.assertEqual((invoice.status, invoice.exception), ("invalid", "marked"))
        self.assertEqual(tx.state, "error")
