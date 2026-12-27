"""The customer page, its status answer and the refund claim page (plain HTTP, no browser)."""

import json
import pathlib
import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import urlparse

import qrcode
import qrcode.constants
import qrcode.image.svg
from lxml import html as lxml_html

from odoo import fields
from odoo.addons.payment import utils as payment_utils
from odoo.tests import HttpCase, tagged
from odoo.tests.common import RecordCapturer, new_test_user

from ..bsv_core import bip21
from ..models.payment_bsv_page import round_to_significant
from .test_key_setup import XPUB0, receive_addresses
from .test_lifecycle_flows import ChannelCase

CLAIM_ADDRESS = receive_addresses(XPUB0)[12]
STATIC = pathlib.Path(__file__).resolve().parent.parent / "static" / "src"
SERVICE_MODULE = "odoo.addons.payment_bsv.models.payment_bsv_service"


def words(element):
    """The visible text of an element with the white space of the markup squeezed."""
    return " ".join(element.text_content().split())


class PageCase(ChannelCase, HttpCase):
    """A live provider on the main network, and a public visitor with plain HTTP requests."""

    def setUp(self):
        super().setUp()
        self.manager = new_test_user(
            self.env, login="bsv_page_manager",
            groups="base.group_user,account.group_account_manager")
        self.env.company.email = "shop@example.com"

    # -- addresses ---------------------------------------------------------------------------

    def token(self, tx):
        return payment_utils.generate_access_token(tx.reference, tx.id, env=self.env)

    def pay_path(self, invoice, token=None, lang=None):
        tx = invoice.transaction_id
        prefix = "/%s" % lang if lang else ""
        return "%s/payment/bsv/pay/%s?access_token=%s" % (prefix, tx.id, token or self.token(tx))

    def status_path(self, invoice, version=None, token=None, lang=None):
        tx = invoice.transaction_id
        prefix = "/%s" % lang if lang else ""
        path = "%s/payment/bsv/status/%s?access_token=%s" % (prefix, tx.id, token or self.token(tx))
        return path + ("&v=%s" % version if version is not None else "")

    # -- requests ----------------------------------------------------------------------------

    def get(self, path, status=200):
        self.env.flush_all()
        response = self.url_open(path, allow_redirects=False)
        self.env.invalidate_all()
        self.assertEqual(response.status_code, status, (path, response.text[:300]))
        return response

    def page(self, invoice, **kwargs):
        response = self.get(self.pay_path(invoice, **kwargs))
        return response, lxml_html.fromstring(response.text)

    def poll(self, invoice, version=None, **kwargs):
        response = self.get(self.status_path(invoice, version, **kwargs))
        return json.loads(response.text)

    # -- payments in a state -----------------------------------------------------------------

    def open_payment(self, **kwargs):
        """A payment that was handed out through the payment form."""
        kwargs.setdefault("amount", 10.0)
        _tx, invoice = self.handed_out(**kwargs)
        return invoice

    def with_state(self, status, exception="none", **values):
        invoice = self.open_payment()
        invoice.write(dict(values, status=status, exception=exception))
        return invoice

    def status_text(self, doc):
        return words(doc.get_element_by_id("bsv-status"))

    def install_french(self):
        if "website" not in self.env or "language_ids" not in self.env["website"]._fields:
            self.skipTest("The website module is not installed in this database.")
        lang = self.env["res.lang"]._activate_lang("fr_FR")
        self.assertTrue(lang.active)
        websites = self.env["website"].search([])
        websites.language_ids = [(4, lang.id)]
        module = self.env["ir.module.module"].search([("name", "=", "payment_bsv")])
        module._update_translations(["fr_FR"], overwrite=True)
        self.env.flush_all()

    def buttons(self, doc):
        return [(words(a), a.get("href")) for a in doc.get_element_by_id("bsv-actions").xpath(".//a")]

    def footer(self, doc):
        return [(words(a), a.get("href")) for a in doc.xpath("//p[contains(@class, 'bsv-footer')]//a")]


@tagged("post_install", "-at_install", "payment_bsv")
class TestPayPage(PageCase):

    def test_a_new_payment_shows_the_amount_the_address_the_countdown_and_one_qr_code(self):
        invoice = self.open_payment()
        response, doc = self.page(invoice)
        self.assertIn("text/html", response.headers["Content-Type"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("noindex", response.headers["X-Robots-Tag"])
        self.assertEqual(words(doc.xpath("//h1[contains(@class, 'bsv-shop')]")[0]),
                         self.env.company.name)
        block = doc.get_element_by_id("bsv-pay-block")
        text = words(block)
        total = bip21.format_amount(int(invoice.expected_sats))
        self.assertIn("This invoice will expire in 15:00", text)
        # With 15 minutes left the timer line is in the markup but hidden.
        self.assertIsNotNone(block.xpath(".//*[@role='timer']/..")[0].get("hidden"))
        self.assertIn("%s BSV" % total, text)
        self.assertIn("Amount Due %s BSV" % total, text)
        self.assertIn(invoice.address, text)
        self.assertEqual(self.status_text(doc), "")
        timer = block.xpath(".//*[@role='timer']")
        self.assertEqual(len(timer), 1)
        # Both copy buttons are real buttons with visible text and a longer accessible name.
        copy_buttons = block.xpath(".//button[@data-bsv-copy]")
        self.assertEqual([(b.get("type"), words(b), b.get("aria-label"), b.get("data-bsv-copy"))
                          for b in copy_buttons],
                         [("button", "Copy", "Copy Amount Due", total),
                          ("button", "Copy", "Copy Address", invoice.address)])
        # Both rows have the same layout: the text, then its copy button.
        self.assertEqual([[c.tag for c in b.getparent()] for b in copy_buttons],
                         [["span", "button"], ["code", "button"]])
        css = (STATIC / "css" / "bsv_pay.css").read_text(encoding="utf-8")
        rule = re.search(r"\.bsv-due,\s*\.bsv-address\s*\{([^}]*)\}", css)
        self.assertIsNotNone(rule)
        self.assertIn("flex: 0 1 auto", rule.group(1))
        self.assertNotIn("flex:", re.search(r"\}\s*\.bsv-address\s*\{([^}]*)\}", css).group(1))
        # The QR code is centered in the card.
        qr_area = css.split(".bsv-qr-area {")[1].split("}")[0]
        self.assertIn("align-items: center", qr_area)
        # One QR code: no switch, no second QR code, no text alternative.
        self.assertEqual(len(block.xpath(".//svg")), 1)
        self.assertFalse(block.xpath(".//*[@data-bsv-switch]"))
        self.assertIsNone(block.xpath(".//svg")[0].get("aria-label"))
        # No outside request is needed: no image or script comes from another host.
        for source in doc.get_element_by_id("wrap").xpath(".//img/@src | .//script/@src | .//link/@href"):
            self.assertFalse(re.match(r"https?://", source), source)

    def test_the_script_and_style_urls_carry_a_version(self):
        invoice = self.open_payment()
        response, doc = self.page(invoice)
        script = doc.xpath("//script[contains(@src, 'bsv_pay.js')]")[0].get("src")
        sheet = doc.xpath("//link[contains(@href, 'bsv_pay.css')]")[0].get("href")
        self.assertRegex(script, r"bsv_pay\.js\?v=[0-9a-f]{10}$")
        self.assertRegex(sheet, r"bsv_pay\.css\?v=[0-9a-f]{10}$")

    def test_the_qr_code_carries_the_standard_link_and_nothing_else_is_offered(self):
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        uri = "bitcoin:%s?sv&amount=%s" % (
            invoice.address, bip21.format_amount(int(invoice.expected_sats)))

        def path_of(data):
            code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
            code.add_data(data)
            code.make(fit=True)
            raw = code.make_image(image_factory=qrcode.image.svg.SvgPathImage).to_string().decode()
            return re.search(r' d="([^"]*)"', raw).group(1)

        shown = doc.xpath("//div[@class='bsv-qr']//path")
        self.assertEqual([p.get("d") for p in shown], [path_of(uri)])
        self.assertFalse(doc.xpath("//*[@id='bsv-qr-address']"))
        self.assertFalse(doc.xpath("//*[@data-bsv-switch]"))
        # The "Pay in wallet" button opens the same link.
        link = doc.get_element_by_id("bsv-pay-block").xpath(".//a[@id='PayInWallet']")
        self.assertEqual(len(link), 1)
        self.assertEqual(words(link[0]), "Pay in wallet")
        self.assertEqual(link[0].get("href"), uri)
        self.assertEqual(link[0].get("target"), "_blank")

    def test_the_browser_tab_shows_the_page_title_and_not_the_template_name(self):
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        title = words(doc.xpath("//title")[0])
        self.assertNotIn("pay_page", title)
        website = self.env["ir.module.module"].search([("name", "=", "website")])
        if website.state == "installed":
            # The title is "Payment | <website name>".
            names = self.env["website"].search([]).mapped("name")
            self.assertIn(title, ["Payment | %s" % name for name in names])

    def test_after_expiry_the_page_offers_no_payment_and_no_timer(self):
        # The status can stay New for a short
        # while after expiry (checking is delayed); the pay block and the timer line are gone.
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        self.assertTrue(doc.xpath("//div[@class='bsv-qr']//svg"))
        invoice.write({"status": "new", "delayed": True,
                       "expires_at": fields.Datetime.now() - timedelta(minutes=1)})
        _response, doc = self.page(invoice)
        block = doc.get_element_by_id("bsv-pay-block")
        self.assertFalse(block.xpath(".//svg"))
        self.assertFalse(block.xpath(".//*[@role='timer']"))
        self.assertFalse(block.xpath(".//*[@data-bsv-copy]"))
        self.assertFalse(block.xpath(".//a"))
        self.assertEqual(words(block), "")
        self.assertEqual(self.status_text(doc), "")

    def test_a_part_paid_page_past_expiry_does_not_ask_for_the_rest(self):
        invoice = self.open_payment()
        invoice.write({"status": "new", "exception": "paid_partial", "delayed": True,
                       "received_sats": int(invoice.expected_sats * 0.4)})
        _response, doc = self.page(invoice)
        block = words(doc.get_element_by_id("bsv-pay-block"))
        self.assertIn("hasn't been paid in full", block)
        self.assertIn("to the address below", block)
        self.assertEqual(self.status_text(doc), "")
        invoice.write({"expires_at": fields.Datetime.now() - timedelta(minutes=1)})
        _response, doc = self.page(invoice)
        for text in (words(doc.get_element_by_id("bsv-status")),
                     words(doc.get_element_by_id("bsv-pay-block"))):
            self.assertNotIn("hasn't been paid in full", text)
            self.assertNotIn("to the address below", text)
        values = invoice._bsv_page_values()
        self.assertFalse(values["show_pay"])
        self.assertEqual(values["status_title"], "Invoice Expired")
        self.assertIn("contact us", " ".join(values["status_paragraphs"]))

    def test_with_javascript_off_the_pay_block_is_hidden_and_the_notice_shows(self):
        # v-cloak on the pay block and a noscript notice.
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        block = doc.get_element_by_id("bsv-pay-block")
        self.assertIsNotNone(block.get("v-cloak"))
        notice = doc.xpath("//noscript")
        self.assertEqual(len(notice), 1)
        self.assertEqual(
            [words(e) for e in notice[0].xpath(".//h2 | .//h5")],
            ["Javascript is currently disabled in your browser.",
             "Please enable Javascript and refresh this page for the best experience."])
        css = (STATIC / "css" / "bsv_pay.css").read_text(encoding="utf-8")
        self.assertIn("[v-cloak]", css)
        self.assertIn("display: none", css.split("[v-cloak]")[1].split("}")[0])
        script = (STATIC / "js" / "bsv_pay.js").read_text(encoding="utf-8")
        self.assertRegex(script, r'(?s)var root = .*?removeAttribute\("v-cloak"\)')

    def test_a_partial_payment_asks_for_the_rest_at_the_same_address(self):
        invoice = self.open_payment()
        self.pay(invoice.address, int(invoice.expected_sats * 0.4))
        self.run_check()
        self.process()
        self.assertEqual((invoice.status, invoice.exception), ("new", "paid_partial"))
        _response, doc = self.page(invoice)
        due = int(invoice.expected_sats) - int(invoice.received_sats)
        # Both lines are inside the pay block, not in the status block.
        self.assertEqual(self.status_text(doc), "")
        block = doc.get_element_by_id("bsv-pay-block")
        self.assertIn("The invoice hasn't been paid in full.", words(block))
        # The line break of the text is a <br>.
        self.assertEqual(
            [line.strip() for line in block.xpath(".//p[contains(@class, 'bsv-still-due')]")[0].itertext()
             if line.strip()],
            ["Please send %s BSV" % bip21.format_amount(due), "to the address below."])
        self.assertEqual(len(block.xpath(".//p[contains(@class, 'bsv-still-due')]//br")), 1)
        block = doc.get_element_by_id("bsv-pay-block")
        self.assertEqual(block.xpath(".//button[@data-bsv-copy]")[0].get("data-bsv-copy"),
                         bip21.format_amount(due))
        # The link in the QR code asks for the amount still due.
        uri = "bitcoin:%s?sv&amount=%s" % (invoice.address, bip21.format_amount(due))
        code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
        code.add_data(uri)
        code.make(fit=True)
        raw = code.make_image(image_factory=qrcode.image.svg.SvgPathImage).to_string().decode()
        self.assertEqual(block.xpath(".//div[@class='bsv-qr']//path")[0].get("d"),
                         re.search(r' d="([^"]*)"', raw).group(1))
        self.assertEqual(block.xpath(".//a[@id='PayInWallet']")[0].get("href"), uri)
        details = words(doc.get_element_by_id("bsv-details-body"))
        self.assertIn("Amount Paid %s BSV" % bip21.format_amount(int(invoice.received_sats)), details)
        # The large figure is what is still due, and the order currency amount is gone.
        self.assertEqual(words(block.xpath(".//strong[contains(@class, 'bsv-total-bsv')]")[0]),
                         "%s BSV" % bip21.format_amount(due))
        self.assertFalse(block.xpath(".//*[contains(@class, 'bsv-total-fiat')]"))

    def test_a_fully_paid_page_has_no_amount_due_row(self):
        invoice = self.open_payment()
        self.pay(invoice.address, int(invoice.expected_sats), confirmed=True)
        self.run_check()
        self.process()
        self.assertEqual(invoice.status, "settled")
        _response, doc = self.page(invoice)
        labels = [words(dt) for dt in doc.get_element_by_id("bsv-details").xpath(".//dt")]
        self.assertIn("Amount Paid", labels)
        self.assertNotIn("Amount Due", labels)

    def test_a_payment_accepted_within_the_tolerance_still_shows_what_is_due(self):
        invoice = self.open_payment()
        short = int(invoice.expected_sats) - 1000
        invoice.write({"threshold_sats": short})
        self.pay(invoice.address, short)
        self.run_check()
        self.assertEqual(invoice.status, "processing")
        _response, doc = self.page(invoice)
        details = words(doc.get_element_by_id("bsv-details-body"))
        self.assertIn("Amount Due %s BSV" % bip21.format_amount(1000), details)

    def test_every_status_shows_its_title_text_and_buttons(self):
        shop = self.env.company.name
        back = ("Return to %s" % shop, "/payment/bsv/return")
        resubmit = ["An invoice is only valid for 15 minutes.",
                    "Return to %s if you would like to resubmit a payment." % shop]
        short = ["An invoice is only valid for 15 minutes.",
                 "This invoice expired with partial payment. Please contact us, so that we can "
                 "fulfill your order."]
        contact = "Please contact us, so that we can fulfill your order."
        valid = "An invoice is only valid for 15 minutes."
        late = [valid, "This invoice was paid after expiration. " + contact]
        unconfirmed = ["This invoice has payments that failed to confirm on time. " + contact]
        full = dict(received_sats="all")
        cases = [
            # (name, values, title, exact paragraphs, buttons)
            ("processing", dict(status="processing"), "Payment Received",
             ["Your payment has been received and is now processing.",
              "Once your payment has received 1 confirmations on the Bitcoin SV blockchain, "
              "your invoice will be settled."], [back]),
            ("processing over", dict(status="processing", exception="paid_over"),
             "Payment Received",
             ["Your payment has been received and is now processing.",
              "Once your payment has received 1 confirmations on the Bitcoin SV blockchain, "
              "your invoice will be settled."], [back]),
            ("settled", dict(status="settled"), "Invoice Paid", [], [back]),
            ("settled over", dict(status="settled", exception="paid_over"), "Invoice Paid", [],
             [back]),
            ("posted order", dict(status="settled", held="pos_closed"), "Invoice Paid", [],
             [back]),
            ("marked settled", dict(status="settled", exception="marked"), "Invoice Paid", [],
             [back]),
            ("expired", dict(status="expired"), "Invoice Expired", resubmit, [back]),
            ("expired partial", dict(status="expired", exception="paid_partial", received_sats=5),
             "Invoice Expired", short, []),
            ("expired late", dict(status="expired", exception="paid_late", **full),
             "Invoice Expired", late, []),
            ("expired late within the tolerance",
             dict(status="expired", exception="paid_late", received_sats=5), "Invoice Expired", late,
             []),
            ("invalid", dict(status="invalid"), "Invoice Expired", resubmit, [back]),
            ("invalid paid", dict(status="invalid", **full), "Invoice Expired", unconfirmed, []),
            ("invalid within the tolerance", dict(status="invalid", received_sats=5),
             "Invoice Expired", unconfirmed, []),
            ("marked invalid", dict(status="invalid", exception="marked"), "Invoice Expired",
             resubmit, [back]),
            ("marked invalid paid", dict(status="invalid", exception="marked", **full),
             "Invoice Expired", [contact], []),
            ("marked invalid partial",
             dict(status="invalid", exception="marked", received_sats=5), "Invoice Expired", short,
             []),
        ]
        for name, values, title, paragraphs, buttons in cases:
            with self.subTest(name):
                invoice = self.open_payment()
                values = dict(values)
                if values.get("received_sats") == "all":
                    values["received_sats"] = invoice.expected_sats
                invoice.write(values)
                _response, doc = self.page(invoice)
                heading = doc.get_element_by_id("bsv-status").xpath(".//h2")[0]
                self.assertEqual(words(heading).rstrip("…").strip(), title)
                icon = heading.xpath(".//i[@data-icon]")
                self.assertEqual([i.get("aria-hidden") for i in icon], ["true"])
                self.assertFalse(heading.xpath(".//*[@aria-label]"))
                # Odoo 20 draws icons with the oi font; Font Awesome is not shipped.
                self.assertIn("oi", icon[0].get("class").split())
                self.assertNotIn("fa", icon[0].get("class").split())
                self.assertTrue(icon[0].get("data-icon"))
                self.assertEqual(
                    [words(p) for p in doc.get_element_by_id("bsv-status").xpath(".//p")],
                    paragraphs)
                # Nothing about a second payment, the data services or an overpayment.
                status = self.status_text(doc)
                for text in ("Do not pay again", "delayed", "more than the requested amount",
                             "Full payment arrived"):
                    self.assertNotIn(text, status)
                # The payment block belongs to New only.
                self.assertEqual(words(doc.get_element_by_id("bsv-pay-block")), "")
                self.assertEqual(self.buttons(doc), buttons)
                # The footer link is there on every screen because the company has an email.
                self.assertEqual(self.footer(doc), [("Contact us", "mailto:shop@example.com")])

    def test_a_payment_that_came_late_is_never_asked_for_again(self):
        invoice = self.open_payment()
        self.run_check(16 * 60)
        self.assertEqual(invoice.status, "expired")
        version = self.poll(invoice)["v"]
        # One service lists the payment: it does not count yet, and the open page changes already.
        self.mc.fail("bananablocks", "timeout")
        self.pay_in_full(invoice)
        self.run_check(60)
        self.assertFalse(invoice.received_sats)
        for late in (False, True):
            answer = self.poll(invoice, version)
            self.assertEqual("was paid after expiration" in answer["html"], late)
            self.assertNotEqual(answer["v"], version)
            self.assertNotIn("resubmit", answer["html"])
            self.assertIn("Please contact us", answer["html"])
            self.assertNotIn("/payment/bsv/return", answer["actions"])
            version = answer["v"]
            self.mc.heal()
            self.run_check(60)
        self.assertEqual((invoice.status, invoice.exception), ("expired", "paid_late"))

    def test_a_payment_that_did_not_confirm_in_time_is_never_asked_for_again(self):
        invoice = self.open_payment()
        self.pay_in_full(invoice)
        self.run_check()
        self.run_check((15 + 1440) * 60 + 60)
        self.assertEqual(invoice.status, "invalid")
        _response, doc = self.page(invoice)
        self.assertEqual(self.status_text(doc),
                         "Invoice Expired This invoice has payments that failed to confirm on time. "
                         "Please contact us, so that we can fulfill your order.")
        self.assertEqual(self.buttons(doc), [])

    def test_a_double_spend_does_not_count_as_money_that_arrived(self):
        invoice = self.open_payment()
        paid = self.pay_in_full(invoice)
        self.mc.arc_status[paid.txid] = "DOUBLE_SPEND_ATTEMPTED"
        self.run_check()
        self.run_check(16 * 60)
        self.assertEqual((invoice.status, invoice.received_sats), ("expired", 0))
        _response, doc = self.page(invoice)
        self.assertIn("resubmit a payment", self.status_text(doc))

    def test_the_texts_for_a_customer_who_paid_in_every_language(self):
        contact = {
            "fr_FR": "Veuillez nous contacter afin que nous puissions traiter votre commande.",
            "de_DE": "Bitte kontaktieren Sie uns, damit wir Ihren Auftrag ausführen können.",
            "es_ES": "Por favor, contáctenos para que podamos completar su pedido.",
            "it_IT": "Si prega di contattarci in modo da poter completare il suo ordine.",
            "nl_NL": "Neem contact met ons op, zodat we uw bestelling kunnen vervullen.",
            "pt_PT": "Por favor, contacte-nos para podermos concluir a sua encomenda.",
        }
        late = {
            "fr_FR": "Cette facture a été payée après expiration.",
            "de_DE": "Diese Rechnung wurde nach Ablauf bezahlt.",
            "es_ES": "Esta factura fue pagada después del vencimiento.",
            "it_IT": "Questa fattura è stata pagata dopo la scadenza.",
            "nl_NL": "Deze factuur werd betaald na vervaldatum.",
            "pt_PT": "Esta fatura foi paga após o vencimento.",
        }
        unconfirmed = {
            "fr_FR": "Cette facture a des paiements qui n'ont pas été confirmés à temps.",
            "de_DE": "Diese Rechnung hat Zahlungen, die nicht rechtzeitig bestätigt wurden.",
            "es_ES": "Esta factura tiene pagos que no se confirmaron a tiempo.",
            "it_IT": "Questa fattura ha pagamenti che non sono stati confermati in tempo.",
            "nl_NL": "Deze factuur heeft betalingen die niet op tijd bevestigd zijn.",
            "pt_PT": "Esta fatura tem pagamentos que falharam ao confirmar no prazo.",
        }
        valid = {
            "fr_FR": "Une facture n'est valide que pendant 15 minutes.",
            "de_DE": "Eine Rechnung ist nur 15 Minuten gültig.",
            "es_ES": "Una factura es válida solo por 15 minutos.",
            "it_IT": "Una fattura è valida solo per 15 minuti.",
            "nl_NL": "Een factuur is slechts geldig voor 15 minuten.",
            "pt_PT": "Uma fatura é válida apenas por 15 minutos.",
        }
        module = self.env["ir.module.module"].search([("name", "=", "payment_bsv")])
        for lang in contact:
            self.env["res.lang"]._activate_lang(lang)
        module._update_translations(list(contact), overwrite=True)
        invoice = self.open_payment()
        for lang, sentence in contact.items():
            for status, exception, expected in (
                    ("expired", "paid_late", "%s %s %s" % (valid[lang], late[lang], sentence)),
                    ("invalid", "none", "%s %s" % (unconfirmed[lang], sentence)),
                    ("invalid", "marked", sentence)):
                with self.subTest((lang, status, exception)):
                    invoice.write({"status": status, "exception": exception,
                                   "received_sats": invoice.expected_sats})
                    values = invoice.with_context(lang=lang)._bsv_page_values()
                    self.assertEqual(" ".join(values["status_paragraphs"]), expected)
                    self.assertEqual(values["status_title"], values["t"]["invoice_expired"])
                    self.assertFalse(values["return_url"])

    def test_the_rate_is_rounded_to_significant_decimals(self):
        invoice = self.open_payment()
        currency = invoice.currency_id
        self.assertEqual(currency.decimal_places, 2)
        for rate, shown in (("13.697572724320441", "13.70"), ("0.0012345", "0.00123"),
                            ("1234.5", "1,234.50")):
            invoice.write({"rate": rate})
            _response, doc = self.page(invoice)
            details = words(doc.get_element_by_id("bsv-details-body"))
            self.assertIn("1 BSV = %s %s" % (shown, currency.name), details)
        # The stored rate is not changed.
        self.assertEqual(invoice.rate, "1234.5")
        self.assertEqual(round_to_significant(Decimal("0.0012345"), 2), (Decimal("0.00123"), 5))
        self.assertEqual(round_to_significant(Decimal("0"), 2), (Decimal("0"), 2))

    def test_the_details_list_shows_the_totals_the_rate_and_the_ids(self):
        self.require_field("sale.order", "access_token", "sale")
        order = self.make_sale_order()
        _tx, invoice = self.order_payment(order)
        _response, doc = self.page(invoice)
        details = doc.get_element_by_id("bsv-details")
        self.assertEqual(words(details.xpath("./summary")[0]), "View Details")
        labels = [words(dt) for dt in details.xpath(".//dt")]
        self.assertEqual(labels, ["Total Price", "Total Fiat", "Exchange Rate",
                                  "Amount Due", "Invoice ID", "Order ID"])
        text = words(details)
        self.assertIn("1 BSV = %s %s" % (invoice._bsv_rate_text(), invoice.currency_id.name), text)
        # The credit is in the footer, outside the closed details.
        self.assertNotIn("Powered by CoinGecko", text)
        self.assertEqual(
            [words(e) for e in doc.xpath("//*[contains(@class, 'bsv-credit')]")],
            ["Powered by CoinGecko"])
        self.assertIn(invoice.transaction_id.reference, text)
        self.assertIn(order.name, text)
        self.assertIn("Order ID: %s" % order.name, words(doc.get_element_by_id("bsv-pay")))

    def test_the_credit_shows_only_for_the_price_source_that_asks_for_it(self):
        for contact in ("shop@example.com", False):
            with self.subTest(contact=contact):
                self.env.company.email = contact
                invoice = self.open_payment()
                invoice.rate_source = "coingecko"
                _response, doc = self.page(invoice)
                self.assertIn("Powered by CoinGecko", words(doc.get_element_by_id("bsv-pay")))
                self.assertNotIn("Powered by CoinGecko", words(doc.get_element_by_id("bsv-details")))
                invoice.rate_source = "bananablocks"
                _response, doc = self.page(invoice)
                self.assertNotIn("Powered by CoinGecko", words(doc.get_element_by_id("bsv-pay")))
                self.assertNotIn("Order ID", [words(dt) for dt in doc.xpath("//dt")])

    def test_the_confirmation_sentence_follows_the_setting(self):
        for policy, expected in (("0", False), ("2", "received 2 confirmations"),
                                 ("6", "received 6 confirmations")):
            with self.subTest(policy):
                invoice = self.open_payment()
                invoice.write({"status": "processing", "speed_policy": policy})
                _response, doc = self.page(invoice)
                status = self.status_text(doc)
                if expected:
                    self.assertIn(expected, status)
                else:
                    self.assertNotIn("confirmations", status)

    def test_a_delayed_check_shows_nothing_on_the_page(self):
        invoice = self.open_payment()
        _response, before = self.page(invoice)
        invoice.write({"delayed": True, "delayed_reason": "only one data service answered"})
        _response, doc = self.page(invoice)
        self.assertEqual(self.status_text(doc), "")
        self.assertNotIn("delayed", words(doc.get_element_by_id("bsv-pay")).lower())
        self.assertNotIn("data service", words(doc.get_element_by_id("bsv-pay")))
        # The page still shows when the services have trouble after the hand-out.
        self.assertIn(invoice.address, words(doc.get_element_by_id("bsv-pay-block")))
        self.assertEqual(doc.get_element_by_id("bsv-pay").get("data-version"),
                         before.get_element_by_id("bsv-pay").get("data-version"))

    def test_the_timer_line_shows_only_in_the_last_five_minutes(self):
        invoice = self.open_payment()
        for left, hidden in ((15 * 60, True), (301, True), (299, False), (30, False)):
            with self.subTest(left):
                invoice.expires_at = fields.Datetime.now() + timedelta(seconds=left)
                _response, doc = self.page(invoice)
                line = doc.get_element_by_id("bsv-pay-block").xpath(".//*[@role='timer']/..")[0]
                self.assertEqual(line.get("hidden") is not None, hidden)
                self.assertIn("This invoice will expire in", words(line))
        # A partly paid invoice has the same timer; the answer of a poll carries the same rule.
        invoice.write({"exception": "paid_partial", "received_sats": 5,
                       "expires_at": fields.Datetime.now() + timedelta(seconds=120)})
        answer = self.poll(invoice, version="x")
        fragment = lxml_html.fromstring("<div>%s</div>" % answer["pay"])
        self.assertIsNone(fragment.xpath(".//*[@role='timer']/..")[0].get("hidden"))

    def test_the_countdown_notice_is_a_hidden_announcer_and_nothing_extra_shows(self):
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        announcer = doc.get_element_by_id("bsv-announcer")
        self.assertEqual((announcer.get("role"), announcer.get("aria-live"), words(announcer)),
                         ("status", "polite", ""))
        self.assertIn("visually-hidden", announcer.get("class").split())
        # It sits outside the parts that a poll replaces, so it keeps its place.
        for part in ("bsv-status", "bsv-pay-block", "bsv-details-body", "bsv-actions"):
            self.assertFalse(doc.get_element_by_id(part).xpath(".//*[@id='bsv-announcer']"), part)
        self.assertEqual(
            doc.get_element_by_id("bsv-pay").get("data-expiry-info"), "This invoice will expire in")
        script = self.get("/payment_bsv/static/src/js/bsv_pay.js").text
        self.assertIn('byId("bsv-announcer")', script)
        self.assertIn("seconds === 30 || seconds === 10 || seconds % 60 === 0", script)
        self.assertNotIn('createElement("p")', script)

    def test_a_new_part_payment_is_spoken_through_the_announcer(self):
        # The part-paid lines sit in the pay block, which has no live region: apply() writes the
        # heading and the amount still due into the announcer when that amount changes.
        script = self.get("/payment_bsv/static/src/js/bsv_pay.js").text
        self.assertIn('querySelector("#bsv-pay-block .bsv-still-due")', script)
        self.assertIn('querySelector("#bsv-pay-block .bsv-status-title")', script)
        self.assertIn("newDue !== oldDue", script)
        self.assertIn('announcer.textContent = heading.textContent.trim() + " " + newDue;', script)
        self.assertRegex(script, r"(?s)function apply\(answer\).*?announcePartial\(oldDue\);\s*tickCountdown\(\);")

    def test_an_answer_that_lands_after_zero_clears_the_pay_block_again(self):
        script = self.get("/payment_bsv/static/src/js/bsv_pay.js").text
        self.assertRegex(script, r"(?s)if \(left === 0\) \{.*?block\.innerHTML\.trim\(\) !== \"\".*?"
                                 r"replace\(\"bsv-pay-block\", \"\"\);.*?if \(!expiredCalled\) \{.*?poll\(\);")
        self.assertNotIn("left === 0 && !expiredCalled", script)

    def test_a_poll_update_keeps_the_keyboard_focus(self):
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        # The status line takes the focus when the control that had it is gone.
        self.assertEqual(doc.get_element_by_id("bsv-status").get("tabindex"), "-1")
        script = self.get("/payment_bsv/static/src/js/bsv_pay.js").text
        self.assertIn("var key = focusKey();", script)
        self.assertIn("restoreFocus(key);", script)
        self.assertIn('byId("bsv-status")', script)

    def test_the_page_returns_to_the_shop_by_itself_only_after_it_sees_settled(self):
        invoice = self.open_payment()
        _response, doc = self.page(invoice)
        self.assertEqual(doc.get_element_by_id("bsv-pay").get("data-return-url"),
                         "/payment/bsv/return")
        script = self.get("/payment_bsv/static/src/js/bsv_pay.js").text
        self.assertIn("RETURN_DELAY_MS = 5000", script)
        self.assertIn('newStatus === "settled" && status !== "settled"', script)

    def test_a_reference_with_a_slash_is_reached_by_the_transaction_id(self):
        move = self.make_customer_invoice()
        tx, invoice = self.handed_out(
            reference="%s-1" % move.name, invoice_ids=[(6, 0, move.ids)])
        self.assertIn("/", tx.reference)
        _response, doc = self.page(invoice)
        self.assertIn(invoice.address, words(doc))
        self.assertIn(tx.reference, words(doc.get_element_by_id("bsv-details")))
        self.assertIn(move.name, words(doc.get_element_by_id("bsv-pay")))

    def test_the_page_root_carries_what_the_script_needs(self):
        invoice = self.open_payment()
        # The page without a prefix keeps the plain status address.
        _response, plain = self.page(invoice)
        self.assertTrue(plain.get_element_by_id("bsv-pay").get("data-status-url").startswith(
            "/payment/bsv/status/"))
        self.install_french()
        _response, doc = self.page(invoice, lang="fr")
        root = doc.get_element_by_id("bsv-pay")
        self.assertEqual(root.get("data-version"), invoice._bsv_page_version())
        self.assertEqual(root.get("data-poll"), "5")
        self.assertEqual(
            root.get("data-status-url"),
            "/fr/payment/bsv/status/%s?access_token=%s" % (
                invoice.transaction_id.id, self.token(invoice.transaction_id)))
        expires = int(root.get("data-expires-at"))
        now = int(root.get("data-server-now"))
        self.assertEqual(expires - now, 15 * 60 * 1000)
        self.assertEqual(root.get("data-copied-text"), "Copié")
        self.assertEqual(
            doc.xpath("//script[starts-with(@src, '/payment_bsv/static/src/js/bsv_pay.js')]")[0].get("defer"),
            "defer")

    def test_the_script_and_the_style_are_served(self):
        for path, kind in (("/payment_bsv/static/src/js/bsv_pay.js", "javascript"),
                           ("/payment_bsv/static/src/css/bsv_pay.css", "css")):
            response = self.get(path)
            self.assertIn(kind, response.headers["Content-Type"])
        style = self.get("/payment_bsv/static/src/css/bsv_pay.css").text
        self.assertIn("prefers-reduced-motion: reduce", style)
        self.assertIn("min-height: 44px", style)
        self.assertIn(":focus-visible", style)

    def test_a_bad_token_an_unknown_id_and_a_refund_transaction_are_not_found(self):
        invoice = self.open_payment()
        tx = invoice.transaction_id
        self.get("/payment/bsv/pay/%s?access_token=wrong" % tx.id, status=404)
        self.get("/payment/bsv/pay/%s" % tx.id, status=404)
        self.get("/payment/bsv/pay/999999999?access_token=%s" % self.token(tx), status=404)
        # A token for another transaction does not open this one.
        _tx2, other = self.handed_out()
        self.get(self.pay_path(invoice, token=self.token(other.transaction_id)), status=404)
        # A transaction without a payment record (a refund) has no page.
        refund = self.new_transaction(operation="refund", amount=-5.0, reference="R-NOPAGE")
        self.get("/payment/bsv/pay/%s?access_token=%s" % (refund.id, self.token(refund)), status=404)


@tagged("post_install", "-at_install", "payment_bsv")
class TestStatusAnswer(PageCase):

    def test_the_answer_carries_the_version_and_the_fragments_only_when_it_changed(self):
        invoice = self.open_payment()
        version = invoice._bsv_page_version()
        self.assertEqual(version, "new/none/0")
        same = self.poll(invoice, version=version)
        self.assertEqual(same, {"v": version, "status": "new", "exception": "none", "poll": 5})
        stale = self.poll(invoice, version="old")
        self.assertEqual(stale["v"], version)
        self.assertEqual(set(stale), {"v", "status", "exception", "poll", "html", "pay", "details", "actions"})
        self.assertIn(invoice.address, stale["pay"])
        missing = self.poll(invoice)
        self.assertIn("html", missing)

    def test_the_answer_is_not_stored_or_indexed(self):
        invoice = self.open_payment()
        response = self.get(self.status_path(invoice, "x"))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("application/json", response.headers["Content-Type"])

    def test_the_version_follows_every_value_that_changes_the_page(self):
        invoice = self.open_payment()
        base = invoice._bsv_page_version()
        for values in ({"status": "processing"}, {"exception": "paid_partial"},
                       {"received_sats": 5}):
            invoice.write(values)
            self.assertNotEqual(invoice._bsv_page_version(), base, values)
            invoice.write({"status": "new", "exception": "none", "held": "none",
                           "received_sats": 0})
            self.assertEqual(invoice._bsv_page_version(), base)
        # A delay and a hold change nothing on the page.
        invoice.write({"delayed": True, "held": "pos_closed"})
        self.assertEqual(invoice._bsv_page_version(), base)

    def test_a_payment_the_woken_check_finds_shows_on_the_next_poll(self):
        invoice = self.open_payment()
        # Not due for a while: only the poll gets it checked.
        invoice.next_check_at = fields.Datetime.now() + timedelta(minutes=30)
        version = invoice._bsv_page_version()
        self.pay(invoice.address, int(invoice.expected_sats))
        calls = len(self.mc.calls)
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check")
        triggers = RecordCapturer(self.env["ir.cron.trigger"].sudo(), [("cron_id", "=", cron.id)])
        with triggers, patch(SERVICE_MODULE + ".time") as clock:
            answer = self.poll(invoice, version=version)
        # The poll answers from the stored data, with no outside call and no wait.
        self.assertEqual(len(self.mc.calls), calls)
        clock.sleep.assert_not_called()
        self.assertEqual(answer, {"v": version, "status": "new", "exception": "none", "poll": 5})
        self.assertEqual(len(triggers.records), 1)
        # The scheduled check it woke finds the payment, and the next poll shows it.
        self.run_check(5)
        answer = self.poll(invoice, version=version)
        self.assertEqual((answer["status"], answer["poll"]), ("processing", 5))
        self.assertNotEqual(answer["v"], version)
        self.assertIn("Payment Received", answer["html"])
        self.assertEqual(answer["pay"].strip(), "")

    def test_the_answer_asks_again_as_long_as_the_payment_is_watched(self):
        invoice = self.open_payment()
        cases = (
            (dict(status="new"), 5), (dict(status="processing"), 5),
            (dict(status="expired"), 30), (dict(status="expired", watching=False), 0),
            (dict(status="settled"), 0), (dict(status="invalid"), 0),
        )
        for values, seconds in cases:
            with self.subTest(values):
                invoice.write(dict({"watching": True}, **values))
                self.assertEqual(self.poll(invoice, version="x")["poll"], seconds)

    def test_a_settled_payment_stops_the_polling_and_shows_the_return_button(self):
        self.require_field("sale.order", "access_token", "sale")
        order = self.make_sale_order(website=True) if "website_id" in self.env["sale.order"]._fields \
            else self.make_sale_order()
        _tx, invoice = self.order_payment(order)
        self.walk_to_settled(invoice)
        answer = self.poll(invoice, version="x")
        self.assertEqual((answer["status"], answer["poll"]), ("settled", 0))
        self.assertIn("Invoice Paid", answer["html"])
        self.assertIn("Return to %s" % self.env.company.name, answer["actions"])
        self.assertIn('href="/payment/bsv/return"', answer["actions"])

    def test_the_answer_needs_the_token(self):
        invoice = self.open_payment()
        tx = invoice.transaction_id
        self.get("/payment/bsv/status/%s?access_token=wrong&v=x" % tx.id, status=404)
        self.get("/payment/bsv/status/%s?v=x" % tx.id, status=404)
        self.get("/payment/bsv/status/%s?access_token=%s&v=x" % (tx.id, self.token(tx)))

    def test_the_page_and_the_answer_use_the_language_in_the_address(self):
        self.install_french()
        invoice = self.with_state("settled")
        _response, doc = self.page(invoice, lang="fr")
        self.assertEqual(doc.get("lang", "").lower().replace("-", "_")[:2], "fr")
        self.assertIn("Facture payée", self.status_text(doc))
        self.assertIn("Voir les détails", words(doc.get_element_by_id("bsv-details")))
        answer = self.poll(invoice, version="x", lang="fr")
        self.assertIn("Facture payée", answer["html"])
        self.opener.cookies.pop("frontend_lang", None)
        english = self.poll(invoice, version="x")
        self.assertIn("Invoice Paid", english["html"])


@tagged("post_install", "-at_install", "payment_bsv")
class TestReturnButton(PageCase):
    """"Return to {shop}" always leads to the module's return route. It is on every result screen
    except the one of a closed payment that received money."""

    def button(self, invoice):
        _response, doc = self.page(invoice)
        return self.buttons(doc)

    def test_a_result_screen_has_the_return_button_and_the_payment_screen_has_none(self):
        label = "Return to %s" % self.env.company.name
        self.assertEqual(self.button(self.open_payment()), [])
        for values in (dict(status="processing"), dict(status="settled"),
                       dict(status="settled", exception="marked"), dict(status="expired"),
                       dict(status="invalid"), dict(status="invalid", exception="marked")):
            with self.subTest(values):
                invoice = self.with_state(**values)
                self.assertEqual(self.button(invoice), [(label, "/payment/bsv/return")])

    def test_a_closed_payment_that_received_money_has_no_button_to_the_payment_step(self):
        for values in (dict(status="expired", exception="paid_partial"),
                       dict(status="expired", exception="paid_late"), dict(status="invalid"),
                       dict(status="invalid", exception="marked")):
            with self.subTest(values):
                invoice = self.with_state(received_sats=5, **values)
                self.assertEqual(self.button(invoice), [])

    def paid_and_vanished(self, **values):
        """A payment that was complete in time, and its transaction is not listed for the moment."""
        invoice = self.open_payment()
        self.output(invoice, **dict({"counted": True, "gone": True}, **values))
        invoice.write({"odoo_target": "pending"})
        return invoice

    def output(self, invoice, sats=None, **values):
        return self.env["payment.bsv.output"].create(dict({
            "invoice_id": invoice.id, "txid": "ab" * 32, "vout": 0,
            "sats": sats or invoice.expected_sats, "first_listed_at": fields.Datetime.now(),
            "on_time": True, "raw_ok": True, "final": True}, **values))

    def test_a_payment_that_vanished_for_a_while_still_shows_as_processing(self):
        invoice = self.paid_and_vanished()
        _response, before = self.page(self.with_state(status="processing"))
        self.advance(16 * 60)
        self.assertIn("/timeout", self.poll(invoice)["v"])
        _response, doc = self.page(invoice)
        self.assertEqual(self.status_text(doc), self.status_text(before))
        self.assertIn("Payment Received", self.status_text(doc))
        self.assertEqual(self.buttons(doc), [
            ("Return to %s" % self.env.company.name, "/payment/bsv/return")])

    def test_a_double_spent_payment_is_not_shown_as_received(self):
        invoice = self.paid_and_vanished()
        self.advance(16 * 60)
        shown = invoice._bsv_page_version()
        invoice.output_ids.write({"gone": False, "double_spend_state": "conflict"})
        self.assertNotEqual(invoice._bsv_page_version(), shown)
        _response, doc = self.page(invoice)
        self.assertNotIn("Payment Received", self.status_text(doc))

    def test_a_payment_one_service_lists_shows_as_processing_when_the_time_is_over(self):
        """The way back leads to the payment step while the transaction is a draft: no button."""
        invoice = self.open_payment()
        self.output(invoice)
        _response, doc = self.page(invoice)
        self.assertIn(invoice.address, words(doc.get_element_by_id("bsv-pay-block")))
        self.advance(16 * 60)
        _response, doc = self.page(invoice)
        self.assertIn("Payment Received", self.status_text(doc))
        self.assertEqual(self.buttons(doc), [])

    def test_a_part_payment_has_no_way_back_when_the_time_is_over(self):
        invoice = self.with_state(status="new", exception="paid_partial", received_sats=5)
        self.output(invoice, sats=5, counted=True)
        self.advance(16 * 60)
        _response, doc = self.page(invoice)
        self.assertIn("Invoice Expired", self.status_text(doc))
        self.assertIn("Please contact us", self.status_text(doc))
        self.assertEqual(self.buttons(doc), [])

    def test_a_part_payment_one_service_lists_shows_as_expired_when_the_time_is_over(self):
        invoice = self.open_payment()
        self.output(invoice, sats=5)
        self.advance(16 * 60)
        _response, doc = self.page(invoice)
        self.assertIn("Invoice Expired", self.status_text(doc))
        self.assertIn("Please contact us", self.status_text(doc))
        self.assertNotIn("resubmit", self.status_text(doc))
        self.assertEqual(self.buttons(doc), [])

    def test_a_payment_that_cannot_be_read_is_not_asked_for_again(self):
        listed = fields.Datetime.to_string(fields.Datetime.now())
        for values in (dict(large_txids="cd" * 32),
                       dict(unfetched_txids=json.dumps({"cd" * 32: [listed, 0]}))):
            with self.subTest(values):
                invoice = self.with_state(status="expired")
                before = invoice._bsv_page_version()
                invoice.write(values)
                self.assertNotEqual(invoice._bsv_page_version(), before)
                _response, doc = self.page(invoice)
                self.assertNotIn("resubmit", self.status_text(doc))
                self.assertIn("Please contact us", self.status_text(doc))
                self.assertEqual(self.buttons(doc), [])

    def test_after_expiry_a_payment_kept_new_shows_the_return_button(self):
        label = "Return to %s" % self.env.company.name
        invoice = self.open_payment()
        self.assertEqual(self.button(invoice), [])
        before = invoice._bsv_page_version()
        invoice.write({"expires_at": fields.Datetime.now() - timedelta(minutes=1)})
        self.assertEqual(self.button(invoice), [(label, "/payment/bsv/return")])
        self.assertEqual(invoice._bsv_page_values()["return_url"], "/payment/bsv/return")
        self.assertEqual(invoice._bsv_page_data()["return_url"], "/payment/bsv/return")
        # The poll answer of a page that is open carries the change, so the button shows at 00:00.
        self.assertNotEqual(invoice._bsv_page_version(), before)
        self.assertIn('href="/payment/bsv/return"', invoice._bsv_render_fragments(
            invoice._bsv_page_values())["actions"])
        # A customer who has paid something is not led back to the payment step.
        invoice.write({"exception": "paid_partial", "received_sats": int(invoice.expected_sats * 0.4)})
        self.assertEqual(self.button(invoice), [])

    def test_the_target_is_the_same_for_every_channel(self):
        label = "Return to %s" % self.env.company.name
        for make in ("website", "sale", "invoice", "pos", "test"):
            with self.subTest(make):
                if make == "website":
                    self.require_field("sale.order", "website_id", "website_sale")
                    _tx, invoice = self.order_payment(self.make_sale_order(website=True))
                elif make == "sale":
                    self.require_field("sale.order", "access_token", "sale")
                    _tx, invoice = self.order_payment(self.make_sale_order())
                elif make == "invoice":
                    _move, _tx, invoice = self.customer_invoice_payment()
                elif make == "pos":
                    self.require_field("payment.transaction", "pos_order_id", "pos_online_payment")
                    _tx, invoice = self.handed_out(pos_order_id=self.make_pos_order().id)
                else:
                    invoice = self.open_payment()
                for status in ("processing", "settled", "expired"):
                    invoice.status = status
                    self.assertEqual(self.button(invoice), [(label, "/payment/bsv/return")], status)

    def test_a_held_point_of_sale_payment_has_the_button_too(self):
        self.require_field("payment.transaction", "pos_order_id", "pos_online_payment")
        tx, invoice = self.handed_out(pos_order_id=self.make_pos_order().id)
        invoice.write({"status": "settled", "held": "pos_closed"})
        self.assertEqual(self.button(invoice),
                         [("Return to %s" % self.env.company.name, "/payment/bsv/return")])

    def test_the_return_route_leads_to_odoos_status_page(self):
        response = self.get("/payment/bsv/return", status=303)
        self.assertEqual(urlparse(response.headers["Location"]).path, "/payment/status")
        # It needs no token and sets no session cookie.
        self.assertNotIn("session_id", response.headers.get("Set-Cookie", ""))
        # A query string changes nothing.
        response = self.get("/payment/bsv/return?access_token=x&a=1", status=303)
        self.assertEqual(urlparse(response.headers["Location"]).path, "/payment/status")

    def test_a_settled_point_of_sale_payment_stops_polling_without_waiting_for_odoo(self):
        self.require_field("payment.transaction", "pos_order_id", "pos_online_payment")
        pos_order = self.make_pos_order()
        tx, invoice = self.handed_out(
            pos_order_id=pos_order.id, landing_route="/pos/pay/confirmation/%s" % pos_order.id)
        self.set_state(tx, "pending")
        invoice.write({"status": "settled", "odoo_target": "done", "watching": False})
        invoice._bsv_record(invoice.odoo_target_seq)
        answer = self.poll(invoice, version="x")
        self.assertEqual((answer["status"], answer["poll"]), ("settled", 0))
        self.assertIn("/payment/bsv/return", answer["actions"])
        self.assertFalse(answer["v"].endswith("/waiting"))

    def make_pos_order(self):
        config = self.env["pos.config"].create({"name": "Bitcoin SV shop"})
        session = self.env["pos.session"].create({
            "config_id": config.id, "user_id": self.env.user.id})
        return self.env["pos.order"].create({
            "session_id": session.id, "company_id": self.env.company.id,
            "amount_total": 10.0, "amount_paid": 0.0, "amount_tax": 0.0, "amount_return": 0.0,
            "pricelist_id": config.pricelist_id.id if config.pricelist_id else False,
            "lines": [],
        })

    def test_a_shop_without_an_email_has_no_contact_link(self):
        invoice = self.with_state("invalid")
        self.env.company.email = False
        _response, doc = self.page(invoice)
        self.assertEqual(self.footer(doc), [])
        self.assertEqual(self.buttons(doc),
                         [("Return to %s" % self.env.company.name, "/payment/bsv/return")])


@tagged("post_install", "-at_install", "payment_bsv")
class TestClaimPage(PageCase):

    def setUp(self):
        super().setUp()
        self.rates = {"USD": "10000"}
        self.enterContext(patch.object(
            type(self.env["payment.bsv.rate"]), "get_rate_info", self._fake_rate))

    def _fake_rate(self, provider, code):
        rate = self.rates.get(code)
        if not rate:
            return None, None, None
        return Decimal(rate), "coingecko", fields.Datetime.now()

    def claim(self, option="rate_then"):
        _tx, invoice = self.handed_out()
        invoice.write({"status": "expired", "exception": "paid_partial", "received_sats": 40000,
                       "settled_sats": 40000, "rate": "10000", "rate_source": "coingecko"})
        return self.env["payment.bsv.refund"]._bsv_create_claim(invoice, "unbooked", option)

    def claim_path(self, claim, token=None):
        return "/payment/bsv/refund/%s?access_token=%s" % (claim.id, token or claim.access_token)

    def claim_page(self, claim, **kwargs):
        response = self.get(self.claim_path(claim, **kwargs))
        return response, lxml_html.fromstring(response.text)

    def submit(self, claim, address, token=None, csrf=None):
        """Post exactly what a browser sends: the form's action and its hidden fields."""
        _response, doc = self.claim_page(claim)
        form = doc.xpath("//form[contains(@class, 'bsv-claim-form')]")[0]
        data = {
            node.get("name"): node.get("value")
            for node in form.xpath(".//input[@type='hidden']")}
        if csrf:
            data["csrf_token"] = csrf
        if token:
            data["access_token"] = token
        data["address"] = address
        action = form.get("action")
        self.assertNotIn("access_token", action)
        self.env.flush_all()
        response = self.url_open(action, data=data, allow_redirects=False)
        self.env.invalidate_all()
        return response

    def test_the_form_carries_the_access_token_a_browser_posts(self):
        claim = self.claim()
        _response, doc = self.claim_page(claim)
        tokens = doc.xpath("//form[contains(@class, 'bsv-claim-form')]//input[@name='access_token']/@value")
        self.assertEqual(tokens, [claim.access_token])

    def test_the_page_shows_the_title_the_amount_and_the_address_field(self):
        claim = self.claim()
        response, doc = self.claim_page(claim)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        reference = claim.invoice_id.transaction_id.reference
        self.assertEqual(words(doc.xpath("//h1")[0]), "Refund %s" % reference)
        text = words(doc.get_element_by_id("bsv-claim"))
        self.assertIn("Available claim", text)
        self.assertIn(claim.amount_text, text)
        label = doc.xpath("//label[@for='bsv-claim-address']")[0]
        field = doc.get_element_by_id("bsv-claim-address")
        self.assertEqual(words(label), "Enter destination to claim funds")
        self.assertEqual(field.get("placeholder"), "Enter destination to claim funds")
        submit = doc.xpath("//div[@id='bsv-claim']//form//button[@type='submit']")[0]
        self.assertEqual(words(submit), "Claim Funds")
        self.assertTrue(doc.xpath("//input[@name='csrf_token']"))
        # Before a claim: the Claims heading and "No claim made yet."
        self.assertIn("Claims No claim made yet.", text)
        self.assertFalse(doc.xpath("//table"))

    def test_a_claim_cancelled_before_any_address_shows_no_claim_row(self):
        claim = self.claim()
        claim.sudo().action_cancel_claim()
        self.assertEqual((claim.state, claim.refund_address), ("cancelled", False))
        _response, doc = self.claim_page(claim)
        text = words(doc.get_element_by_id("bsv-claim"))
        self.assertIn("Claims No claim made yet.", text)
        self.assertFalse(doc.xpath("//table"))
        self.assertFalse(doc.xpath("//form[contains(@class, 'bsv-claim-form')]"))

    def test_a_fiat_claim_shows_its_amount_and_no_rate_sentence(self):
        claim = self.claim("fiat")
        _response, doc = self.claim_page(claim)
        text = words(doc.get_element_by_id("bsv-claim"))
        self.assertIn(claim.amount_text, text)
        self.assertIn("USD", claim.amount_text)
        self.assertNotIn("at the rate when the refund", text)

    def test_a_good_address_shows_one_message_then_the_claims_table(self):
        claim = self.claim()
        _page, form = self.claim_page(claim)
        csrf = form.xpath("//input[@name='csrf_token']/@value")[0]
        response = self.submit(claim, "  %s " % CLAIM_ADDRESS, csrf=csrf)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"].split("?")[0], "/payment/bsv/refund/%s" % claim.id)
        claim.invalidate_recordset()
        self.assertEqual((claim.state, claim.refund_address), ("approved", CLAIM_ADDRESS))
        _response, doc = self.claim_page(claim)
        text = words(doc.get_element_by_id("bsv-claim"))
        self.assertIn(
            "Your claim request of %s to %s has been submitted and is awaiting payment"
            % (claim.amount_text, CLAIM_ADDRESS), text)
        self.assertFalse(doc.xpath("//div[@id='bsv-claim']//form"))
        heads = [words(th) for th in doc.xpath("//table//th")]
        self.assertEqual(heads, ["Destination", "Method", "Amount requested", "Status"])
        cells = [words(td) for td in doc.xpath("//table//tbody//td")]
        self.assertEqual(cells, [CLAIM_ADDRESS, "BSV", claim.amount_text, "Awaiting Payment"])
        self.assertNotIn("Your address was received", text)
        # The message shows once.
        _response, doc = self.claim_page(claim)
        self.assertNotIn("has been submitted", words(doc.get_element_by_id("bsv-claim")))
        self.assertTrue(doc.xpath("//table"))

    def test_a_claim_that_waits_for_approval_says_so(self):
        claim = self.claim("fiat")
        _page, form = self.claim_page(claim)
        csrf = form.xpath("//input[@name='csrf_token']/@value")[0]
        self.submit(claim, CLAIM_ADDRESS, csrf=csrf)
        claim.invalidate_recordset()
        self.assertEqual(claim.state, "address_received")
        _response, doc = self.claim_page(claim)
        text = words(doc.get_element_by_id("bsv-claim"))
        self.assertIn("has been submitted and is awaiting approval", text)
        self.assertEqual([words(td) for td in doc.xpath("//table//tbody//td")][3], "Awaiting Approval")

    def test_a_second_submit_goes_to_the_page_and_changes_nothing(self):
        claim = self.claim()
        _page, form = self.claim_page(claim)
        csrf = form.xpath("//input[@name='csrf_token']/@value")[0]
        self.submit(claim, CLAIM_ADDRESS, csrf=csrf)
        # The form is gone, so post what a stale page would send.
        data = {"csrf_token": csrf, "access_token": claim.access_token,
                "address": receive_addresses(XPUB0)[13]}
        response = self.url_open("/payment/bsv/refund/%s" % claim.id, data=data, allow_redirects=False)
        self.assertEqual(response.status_code, 303)
        claim.invalidate_recordset()
        self.assertEqual(claim.refund_address, CLAIM_ADDRESS)

    def test_a_bad_address_shows_the_error_and_keeps_the_claim_waiting(self):
        claim = self.claim()
        response = self.submit(claim, "not an address")
        self.assertEqual(response.status_code, 200)
        doc = lxml_html.fromstring(response.text)
        alert = doc.get_element_by_id("bsv-claim-error")
        self.assertEqual(alert.get("role"), "alert")
        self.assertEqual(words(alert), "A valid address was not provided")
        field = doc.get_element_by_id("bsv-claim-address")
        self.assertEqual((field.get("aria-invalid"), field.get("aria-describedby"), field.get("value")),
                         ("true", "bsv-claim-error", "not an address"))
        claim.invalidate_recordset()
        self.assertEqual(claim.state, "waiting_address")

    def test_a_shop_address_is_accepted_like_any_valid_destination(self):
        claim = self.claim()
        response = self.submit(claim, claim.invoice_id.address)
        self.assertEqual(response.status_code, 303)
        claim.invalidate_recordset()
        self.assertEqual((claim.state, claim.refund_address), ("approved", claim.invoice_id.address))

    def test_each_later_state_shows_its_status_in_the_table_and_no_form(self):
        claim = self.claim()
        claim.refund_address = CLAIM_ADDRESS
        labels = {
            "address_received": "Awaiting Approval", "approved": "Awaiting Payment",
            "sent": "In Progress", "done": "Completed", "cancelled": "Cancelled"}
        for state, label in labels.items():
            with self.subTest(state):
                claim.state = state
                _response, doc = self.claim_page(claim)
                box = words(doc.get_element_by_id("bsv-claim"))
                self.assertEqual([words(td) for td in doc.xpath("//table//tbody//td")][3], label)
                self.assertFalse(doc.xpath("//div[@id='bsv-claim']//form"))
                self.assertNotIn("Available claim", box)
                for old in ("The refund was sent.", "The refund is complete.",
                            "This refund was cancelled. Please contact the shop.",
                            "Your address was received."):
                    self.assertNotIn(old, box)

    def test_the_token_is_needed_for_the_page_and_for_the_submit(self):
        claim = self.claim()
        other = self.claim()
        self.get("/payment/bsv/refund/%s" % claim.id, status=404)
        self.get(self.claim_path(claim, token="wrong"), status=404)
        self.get(self.claim_path(claim, token=other.access_token), status=404)
        self.get("/payment/bsv/refund/999999999?access_token=%s" % claim.access_token, status=404)
        response = self.submit(claim, CLAIM_ADDRESS, token=other.access_token)
        self.assertEqual(response.status_code, 404)
        claim.invalidate_recordset()
        self.assertEqual(claim.state, "waiting_address")

    def test_a_payment_token_does_not_open_a_claim_and_a_claim_token_does_not_open_a_payment(self):
        claim = self.claim()
        tx = claim.invoice_id.transaction_id
        self.get("/payment/bsv/pay/%s?access_token=%s" % (tx.id, claim.access_token), status=404)
        self.get("/payment/bsv/refund/%s?access_token=%s" % (claim.id, self.token(tx)), status=404)

    def test_a_post_without_the_csrf_token_is_refused(self):
        claim = self.claim()
        response = self.submit(claim, CLAIM_ADDRESS, csrf="wrong")
        self.assertEqual(response.status_code, 400)
        claim.invalidate_recordset()
        self.assertEqual(claim.state, "waiting_address")
