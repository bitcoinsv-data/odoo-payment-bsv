"""Translation files: complete, consistent and covering every text in the code."""

import ast
import json
import pathlib
import re

from odoo.tests import TransactionCase, tagged
from odoo.tools import file_open
from odoo.tools.translate import TranslationModuleReader, translation_file_reader

MODULE = pathlib.Path(__file__).resolve().parent.parent
LANGS = ("fr", "de", "es", "it", "nl", "pt")
# A text of this module has a translation only when the checkout locale files give one for the
# same text, or Odoo 20 itself translates the identical string. Every other text is empty in the .po
# files and Odoo shows it in English. Nothing is translated by hand.
# Texts that the checkout locale files translate.
CHECKOUT_TEXTS = (
    'Address',
    'Amount Due',
    'Amount Paid',
    'An invoice is only valid for {minutes} minutes.\n\nReturn to {shop} if you would like to resubmit a payment.',
    'An invoice is only valid for {minutes} minutes.\n\nThis invoice expired with partial payment. Please contact us, so that we can fulfill your order.',
    'An invoice is only valid for {minutes} minutes.\n\nThis invoice was paid after expiration. Please contact us, so that we can fulfill your order.',
    'Contact us',
    'Copied',
    'Copy',
    'Exchange Rate',
    'Invoice Expired',
    'Invoice ID',
    'Invoice Paid',
    'Once your payment has received {count} confirmations on the {chain} blockchain, your invoice will be settled.',
    'Order ID',
    'Pay in wallet',
    'Payment Received',
    'Please send {amount}\nto the address below.',
    'Return to {shop}',
    "The invoice hasn't been paid in full.",
    'This invoice has payments that failed to confirm on time. Please contact us, so that we can fulfill your order.',
    'This invoice will expire in',
    'Total Fiat',
    'Total Price',
    'View Details',
    'Your payment has been received and is now processing.',
)

# Texts whose translation is the one in Odoo 20's own .po files (a language where Odoo has none stays empty).
ODOO_OWN = (
    'Accepted',
    'Access Token',
    'Action Needed',
    'Active',
    'Amount',
    'Approve',
    'Attachment Count',
    'Booked',
    'Cancel',
    'Canceled',
    'Cancelled',
    'Close',
    'Code',
    'Code must be unique.',
    'Company',
    'Completed',
    'Confirm',
    'Connection Test Successful!',
    'Connection failed',
    'Connection test failed: %s',
    'Continue',
    'Counted',
    'Created by',
    'Created on',
    'Currency',
    'Currency rate unavailable.',
    'Custom amount',
    'Custom currency',
    'Date',
    'Destination',
    'Disconnect',
    'Done',
    'Draft',
    'Error',
    'Exception',
    'Expiration Date',
    'Expired',
    'Export',
    'Family',
    'File',
    'Filename',
    'Followers',
    'Followers (Partners)',
    'From',
    'General Information',
    'Has Message',
    'Height',
    'ID',
    'If checked, new messages require your attention.',
    'If checked, some messages have a delivery error.',
    'In Progress',
    'Invalid',
    'Is Follower',
    'Key',
    'Key must be unique.',
    'Kind',
    'Last Error',
    'Last Updated by',
    'Last Updated on',
    'Live',
    'Main',
    'Manually confirmed by the user.',
    'Message Delivery error',
    'Messages',
    'Method',
    'Name',
    'New',
    'None',
    'Number of Actions',
    'Number of errors',
    'Number of messages requiring action',
    'Number of messages with delivery error',
    'On Hold',
    'Only administrators can execute this action.',
    'Option',
    'Options',
    'Paid on',
    'Payment',
    'Payment Date',
    'Payment Provider',
    'Payment Refund Wizard',
    'Payment Status',
    'Payment Transaction',
    'Payments',
    'Pending',
    'Please enter a positive whole number.',
    'Processing',
    'Provider',
    'Provider %s is not properly configured.',
    'Providers',
    'Rate',
    'Ratings',
    'Reference',
    'Refund',
    'Refund in process',
    'Refunded Amount',
    'Refunds',
    'SMS Delivery error',
    'Share Link',
    'Skipped',
    'Source',
    'Source Document',
    'Status',
    'Technical error. Please try again later.',
    'Test',
    'Test Connection',
    'The internal reference of the transaction',
    'The percentage tolerance must be between 0 and 100.',
    'The technical code of this payment provider.',
    'The value must be between %s and %s',
    'These fields cannot be modified: %(fields)s',
    "This action isn't available for this document.",
    'Time',
    'Tolerance',
    'Transaction',
    'Transaction ID',
    'Unavailable',
    "You are not allowed to create '%(document_kind)s' (%(document_model)s) records.",
    "You are not allowed to modify '%(document_kind)s' (%(document_model)s) records.",
    'You cannot edit a payment for a posted order.',
    'Your payment has been authorized.',
    'Your payment has been cancelled.',
    'Your payment has been processed but is waiting for approval.',
    'Your payment has been processed.',
)

# Odoo 20's single agreed translation of each ODOO_OWN text, per language (read from every i18n/<lang>.po
# of the Odoo 20 source tree; a text is listed only when every file that has it gives the same value).
# A text Odoo does not translate, or translates in different ways, is empty in the module.
ODOO_AGREED = json.loads((pathlib.Path(__file__).resolve().parent / "odoo_own_translations.json")
                         .read_text(encoding="utf-8"))

HOLES = re.compile(r"\{\w+\}|%\(\w+\)\w|%[sd]")


def _read(name):
    """Return {msgid: msgstr} for one translation file."""
    with file_open("payment_bsv/i18n/%s" % name, mode="rb") as handle:
        handle.seek(0)
        rows = {}
        for row in translation_file_reader(handle, fileformat="po"):
            if row.get("src"):
                rows[row["src"]] = row.get("value") or ""
        return rows


def _strings(node):
    """All plain strings found in a constant, a tuple or the values of a dict."""
    if isinstance(node, ast.Dict):
        return [text for value in node.values for text in _strings(value)]
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    return [text for child in ast.iter_child_nodes(node) for text in _strings(child)]


def _code_texts():
    """Every text passed to the translation function, constants resolved."""
    trees = []
    constants = {}
    dicts = {}
    for path in sorted(MODULE.rglob("*.py")):
        if "tests" in path.parts or "bsv_core" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        trees.append(tree)
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                value = node.value
                if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name)                         and isinstance(value.slice, ast.Constant):
                    found = dicts.get((value.value.id, value.slice.value), [])
                else:
                    found = _strings(value)
                    if isinstance(value, ast.Dict):
                        for key, item in zip(value.keys, value.values):
                            if isinstance(key, ast.Constant):
                                dicts[(name, key.value)] = _strings(item)
                constants.setdefault(name, []).extend(found)
    texts = set()
    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in ("_", "_lt"):
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                texts.add(arg.value)
            elif isinstance(arg, ast.Name):
                texts.update(constants.get(arg.id, []))
            elif isinstance(arg, ast.Subscript) and isinstance(arg.value, ast.Name):
                texts.update(constants.get(arg.value.id, []))
    return texts


@tagged("post_install", "-at_install", "payment_bsv")
class TestTranslations(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.template = _read("payment_bsv.pot")
        cls.files = {lang: _read("%s.po" % lang) for lang in LANGS}

    def test_every_file_is_there(self):
        for name in ["payment_bsv.pot"] + ["%s.po" % lang for lang in LANGS]:
            self.assertTrue((MODULE / "i18n" / name).is_file(), name)
        self.assertTrue(self.template)

    def test_a_translation_exists_only_for_a_text_with_a_source(self):
        sourced = set(CHECKOUT_TEXTS) | set(ODOO_OWN)
        for lang, rows in self.files.items():
            for msgid, msgstr in rows.items():
                if msgstr:
                    self.assertIn(msgid, sourced, "%s: %r" % (lang, msgid[:60]))

    def test_the_source_lists_are_current(self):
        self.assertFalse((set(CHECKOUT_TEXTS) | set(ODOO_OWN)) - set(self.template))
        self.assertFalse(set(CHECKOUT_TEXTS) & set(ODOO_OWN))
        for msgid in CHECKOUT_TEXTS + ODOO_OWN:
            self.assertTrue(any(rows.get(msgid) for rows in self.files.values()), msgid[:60])

    def test_odoo_own_texts_use_the_one_translation_odoo_has(self):
        for lang, rows in self.files.items():
            agreed = ODOO_AGREED[lang]
            self.assertFalse(set(agreed) - set(ODOO_OWN), lang)
            for msgid in ODOO_OWN:
                self.assertEqual(rows[msgid], agreed.get(msgid, ""), "%s: %r" % (lang, msgid))

    def test_every_copied_checkout_text_is_translated_in_every_language(self):
        for lang, rows in self.files.items():
            for msgid in CHECKOUT_TEXTS:
                self.assertTrue(rows.get(msgid), "%s: %r" % (lang, msgid[:60]))

    def test_no_stray_entries(self):
        for lang, rows in self.files.items():
            self.assertFalse(set(rows) - set(self.template), lang)

    def test_placeholders_and_tags_match(self):
        for lang, rows in self.files.items():
            for msgid, msgstr in rows.items():
                if not msgstr:
                    continue
                self.assertEqual(sorted(HOLES.findall(msgid)), sorted(HOLES.findall(msgstr)),
                                 "%s: %r" % (lang, msgid[:60]))
                self.assertEqual(msgid.count("<"), msgstr.count("<"), "%s: %r" % (lang, msgid[:60]))

    def test_every_code_text_is_in_the_template(self):
        missing = sorted(text for text in _code_texts() if text not in self.template)
        self.assertEqual(missing, [])

    def test_the_template_is_what_odoo_exports_for_the_module(self):
        exported = {row[4] for row in TranslationModuleReader(self.env.cr, modules=["payment_bsv"])
                    if row[4]}
        # The rating field label exists only where Odoo's rating module is installed.
        optional = {"Ratings"}
        self.assertEqual(sorted(exported - set(self.template)), [])
        self.assertEqual(sorted(set(self.template) - exported - optional), [])

    def test_customer_page_texts_come_from_the_checkout_translations(self):
        self.assertEqual(self.files["fr"]["Invoice Paid"], "Facture payée")
        self.assertEqual(self.files["de"]["Address"], "Adresse")
        self.assertEqual(self.files["es"]["Copy"], "Copiar")
        self.assertEqual(self.files["fr"]["Return to {shop}"], "Retourner sur {shop}")
        for lang, rows in self.files.items():
            self.assertNotEqual(rows["Payment Received"], "Payment Received", lang)

    def test_notice_for_copied_texts_is_shipped(self):
        notice = (MODULE / "LICENSE-BTCPAY.txt").read_text(encoding="utf-8")
        self.assertIn("MIT", notice)
        self.assertTrue((MODULE / "LICENSE-BTCPAY-TRANSLATOR.txt").is_file())

    def test_python_translations_load(self):
        from odoo.tools.translate import code_translations  # noqa: PLC0415
        for lang, text in (("fr", "Invoice Paid"), ("de", "Invoice Paid")):
            loaded = code_translations.get_python_translations("payment_bsv", lang)
            self.assertTrue(loaded.get(text), (lang, text))
