import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.addons.payment import utils as payment_utils
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)
_logger = logging.getLogger(__name__)

CHAIN_FRESH_MINUTES = 15
CRON_FRESH_MINUTES = 10
# Chain data families of each network. Payments can start while two of them answered in the last
# 15 minutes: confirmed outputs are counted with any two of them.
HEALTH_FAMILIES = {"main": ("bsva", "bananablocks", "bitails"), "test": ("bsva", "bitails")}
HEALTH_NEEDED = 2

# Why a payment cannot start. Only the "rate" reason hides the method at checkout, in Odoo's
# availability report (debug mode); the others make the payment fail with one customer text.
# The "key" reason reaches only the English server log, so it is a plain string, not translated.
KEY_LOG_REASON = (
    "Bitcoin SV has no wallet key yet. Set up a wallet key on the Bitcoin SV payment provider.")
GATE_TEXTS = {
    "network": _lt("The wallet key is for the other network."),
    "chain": _lt("BSV is not fully synched"),
    "service": _lt("Connection failed"),
    "cron": _lt("The payment check is not running."),
    "rate": _lt("Currency rate unavailable."),
}

SPEED_POLICIES = [
    ("0", "Is unconfirmed"),
    ("1", "Has at least 1 confirmation"),
    ("2", "Has at least 2 confirmations"),
    ("6", "Has at least 6 confirmations"),
]


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    code = fields.Selection(
        selection_add=[("bsv", "Bitcoin SV")], ondelete={"bsv": "set default"},
    )
    bsv_key_id = fields.Many2one(
        "payment.bsv.key", string="Wallet", ondelete="restrict",
        groups="base.group_system",
    )
    # The result of the last Test Connection, kept on the form.
    bsv_connection_status = fields.Char(string="Connection Status", readonly=True, copy=False)
    bsv_speed_policy = fields.Selection(
        SPEED_POLICIES,
        string="Consider the invoice settled when the payment transaction …",
        default="1",
    )
    bsv_invoice_expiration = fields.Integer(
        string="Invoice expires if the full amount has not been paid after … minutes",
        default=15,
    )
    bsv_monitoring_expiration = fields.Integer(
        string="Payment invalid if transactions fails to confirm … minutes after invoice expiration",
        default=1440,
    )
    bsv_payment_tolerance = fields.Float(
        string="Consider the invoice paid even if the paid amount is … % less than expected",
        digits=(5, 2),
        default=0,
    )
    bsv_refund_variant = fields.Selection(
        [
            ("fiat", "The invoice currency, at the rate when the refund will be sent."),
            ("rate_then", "The crypto currency price, at the rate the invoice got paid."),
            ("current_rate", "The crypto currency price, at the current rate."),
        ],
        string="How much to refund?",
        default="fiat",
    )

    # === COMPUTE METHODS === #

    def _compute_feature_support_fields(self):
        """Override of `payment` to declare the features of Bitcoin SV."""
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == "bsv").update({
            "support_express_checkout": False,
            "support_manual_capture": None,
            "support_refund": "partial",
            "support_tokenization": False,
        })

    # === CONSTRAINT METHODS === #

    @api.constrains("bsv_invoice_expiration", "bsv_monitoring_expiration",
                    "bsv_payment_tolerance")
    def _check_bsv_settings(self):
        for provider in self.filtered(lambda p: p.code == "bsv"):
            if not 1 <= provider.bsv_invoice_expiration <= 34560:
                raise ValidationError(self.env._(
                    "The value must be between %s and %s", 1, 34560))
            if not 10 <= provider.bsv_monitoring_expiration <= 34560:
                raise ValidationError(self.env._(
                    "The value must be between %s and %s", 10, 34560))
            if not 0 <= provider.bsv_payment_tolerance <= 100:
                raise ValidationError(self.env._(
                    "The percentage tolerance must be between 0 and 100."))

    @api.constrains("is_live", "is_published", "bsv_key_id")
    def _check_bsv_can_be_enabled(self):
        for provider in self.filtered(lambda p: p.code == "bsv" and (p.is_live or p.is_published)):
            key = provider.sudo().bsv_key_id
            if not key:
                raise ValidationError(self.env._(
                    "Provider %s is not properly configured.", provider.name))
            if provider.is_live and key.network != "main":
                raise ValidationError(self.env._(
                    "You cannot set the provider to live mode until a main network wallet key "
                    "is set up."))
            if not provider.is_live and key.network != "test":
                raise ValidationError(self.env._(
                    "You cannot set the provider to test mode while it uses a main network "
                    "wallet key."))

    # === BUSINESS METHODS === #

    def action_bsv_set_up_key(self):
        """Open the wallet key setup wizard."""
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(self.env._("Only administrators can execute this action."))
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Set up a wallet"),
            "res_model": "payment.bsv.key.setup",
            "view_mode": "form",
            "target": "new",
            "context": {"default_provider_id": self.id},
        }

    def action_bsv_disconnect(self):
        """Clear the wallet key and turn the provider off. The key record stays: payments refer to it."""
        self.ensure_one()
        self.write({"bsv_key_id": False, "is_published": False, "is_live": False,
                    "bsv_connection_status": False})
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": self.env._("Bitcoin SV"),
                "message": self.env._("On-Chain payment for BSV has been removed."),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def action_bsv_test_connection(self):
        """Run a chain step, then the checks a payment needs. One notification, success or failure.

        The step asks WhatsOnChain, and BananaBlocks on the main network, for their tip, and
        Bitails too unless it answered in the last 10 minutes. It then reads the headers that are
        not stored yet. On an empty or stale header store this is the first sync: 4,032 headers
        from BananaBlocks on the main network; on the test network, 50 from Bitails, one call per
        header. After that, new headers come from BananaBlocks on the main network (at most the
        next 10 from Bitails, one call per header, when BananaBlocks does not answer) and from
        Bitails on the test network, one call per header. When the next header does not link to
        the stored ones, it reads the last 20 stored headers again on the test network (144 on the
        main network), and the whole stored window when the fork is deeper: from BananaBlocks on
        the main network, and from Bitails on the test network, one call per header. While
        another run holds the chain row (the scheduled check or another click), nothing is asked:
        the answers of the last 15 minutes then decide.
        """
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(self.env._("Only administrators can execute this action."))
        provider = self.sudo()
        key = provider.bsv_key_id
        if provider.code != "bsv" or not key:
            raise UserError(self.env._("Provider %s is not properly configured.", self.name))
        network = "main" if provider.is_live else "test"
        chain = self.env["payment.bsv.chain"].sudo().search([("network", "=", network)], limit=1)
        unanswered = ()
        if key.network == network and chain:
            # On an empty header store this is also the first header sync.
            step = chain._step(force=True)
            if step.get("ran"):
                unanswered = tuple(step.get("unanswered") or ())
        failed = provider._bsv_gate_failed(provider.company_id.currency_id, unanswered=unanswered)
        if failed:
            message = self.env._("Connection test failed: %s", self.env._(GATE_TEXTS[failed]))
            provider.bsv_connection_status = "\u274c " + message
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": self.env._("Bitcoin SV"),
                    "message": message,
                    "type": "danger",
                    "sticky": True,
                    # Reloads the form, so the saved Connection Status shows under the notice.
                    "next": {"type": "ir.actions.act_window_close"},
                },
            }
        provider.bsv_connection_status = "\u2705 " + self.env._("Connection Test Successful!")
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": self.env._("Bitcoin SV"),
                "message": self.env._("Connection Test Successful!"),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def _bsv_unavailable_reason(self, currency=None):
        """Return why this provider cannot take a payment now, or an empty string (English)."""
        failed = self._bsv_gate_failed(currency)
        if failed == "key":
            return KEY_LOG_REASON
        return self.with_context(lang="en_US").env._(GATE_TEXTS[failed]) if failed else ""

    def _bsv_gate_failed(self, currency=None, rate_only=False, unanswered=()):
        """The key in `GATE_TEXTS` of the first gate that fails, or an empty string.

        With `rate_only` only the rate gate is tested: it is the one that hides the method at
        checkout, and only for a currency that every rate source answered without a rate. A
        source that does not answer leaves the method shown and Pay fails with the usual text.
        The families in `unanswered` were just asked and gave no answer: they do not count.
        """
        self.ensure_one()
        provider = self.sudo()
        if rate_only:
            if currency is not None and provider._bsv_rate_unquoted(currency):
                return "rate"
            return ""
        key = provider.bsv_key_id
        if not key:
            return "key"
        network = "main" if provider.is_live else "test"
        if key.network != network:
            return "network"
        chain = self.env["payment.bsv.chain"].sudo().search([("network", "=", network)], limit=1)
        now = fields.Datetime.now()
        chain_limit = now - timedelta(minutes=CHAIN_FRESH_MINUTES)
        # The services first: when none answers, the headers cannot be synced either.
        answered = [
            family for family in HEALTH_FAMILIES[network]
            if family not in unanswered and chain
            and chain["last_ok_" + family] and chain["last_ok_" + family] >= chain_limit]
        if len(answered) < HEALTH_NEEDED:
            return "service"
        if not (chain.synced and not chain.floor_tripped
                and chain.last_ok_at and chain.last_ok_at >= chain_limit):
            return "chain"
        if not self._bsv_cron_running(chain):
            return "cron"
        if currency is not None and not provider._bsv_rate_available(currency):
            return "rate"
        return ""

    def _bsv_cron_running(self, chain):
        """The scheduled check is active and finished a run for this network in the last 10 minutes."""
        cron = self.env.ref("payment_bsv.ir_cron_bsv_check", raise_if_not_found=False)
        if not (cron and cron.sudo().active):
            return False
        limit = fields.Datetime.now() - timedelta(minutes=CRON_FRESH_MINUTES)
        return bool(chain.last_cron_ok_at and chain.last_cron_ok_at >= limit)

    def _bsv_rate_unquoted(self, currency):
        """Whether every price source answered and none quotes the currency."""
        return bool(self.env["payment.bsv.rate"].sudo().currency_unquoted(self, currency.name))

    def _bsv_rate_available(self, currency):
        """Whether a rate exists for the currency. Hidden when rates cannot be read."""
        rate_model = self.env["payment.bsv.rate"].sudo()
        if not hasattr(rate_model, "get_rate"):
            return False
        return bool(rate_model.get_rate(self, currency.name))

    @api.model
    def _find_available_providers(self, company_id, partner_id, *args, report=None, **kwargs):
        """Override of `payment`: hide Bitcoin SV for a currency that no rate source quotes."""
        providers = super()._find_available_providers(
            company_id, partner_id, *args, report=report, **kwargs)
        currency_id = kwargs.get("currency_id")
        currency = self.env["res.currency"].browse(currency_id).exists() if currency_id else None
        for provider in providers.filtered(lambda p: p.code == "bsv"):
            failed = provider._bsv_gate_failed(currency, rate_only=True)
            if failed:
                providers -= provider
                payment_utils.add_to_report(
                    report, provider, available=False, reason=self.env._(GATE_TEXTS[failed]))
        return providers

    def _get_default_payment_method_codes(self):
        """Override of `payment` to return the default payment method codes."""
        self.ensure_one()
        if self.code != "bsv":
            return super()._get_default_payment_method_codes()
        return {"bsv"}
