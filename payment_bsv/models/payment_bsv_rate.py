from datetime import timedelta
from decimal import Decimal

from odoo import api, fields, models

from ..bsv_core.rates import BANANABLOCKS_CURRENCIES


RATE_SOURCES = [
    ("coingecko", "CoinGecko"),
    ("bananablocks", "BananaBlocks"),
]
# Service records the price sources are read through. Main-network sources are used
# in test mode too.
SOURCE_SERVICES = {
    "coingecko": "coingecko",
    "bananablocks": "bb_main",
}
# The price sources, in the order they are asked: CoinGecko first, then BananaBlocks.
RATE_ORDER = ("coingecko", "bananablocks")
REUSE_SECONDS = 60
# The currencies a source quotes, when it says so in its documentation. A source is not asked
# for any other currency.
SOURCE_CURRENCIES = {"bananablocks": BANANABLOCKS_CURRENCIES}
CREDIT_TEXT = {"coingecko": "Powered by CoinGecko"}


class PaymentBsvRate(models.Model):
    _name = "payment.bsv.rate"
    _description = "Bitcoin SV exchange rate"
    _rec_name = "currency"

    _source_currency_unique = models.Constraint("UNIQUE(source, currency)")

    source = fields.Selection(RATE_SOURCES, required=True)
    currency = fields.Char(size=3, required=True)
    # Empty when the source answered that it has no rate for the currency.
    rate = fields.Char(string="Rate (currency units per 1 BSV)", required=True)
    fetched_at = fields.Datetime(required=True)

    # === RATES === #

    @api.model
    def _cached(self, source, code, now):
        """`(rate, fetched_at)` of a row that is under 60 seconds old, or None.

        The rate is None when the source answered that it has no rate for the currency.
        Read on a new cursor: the request's own cursor works on a snapshot, so it cannot see a
        row that `_store` committed after the request began (Odoo 20 `odoo/sql_db.py`, repeatable
        read). A second ask in the same request would then call the source again.
        """
        self.flush_model()
        with self.env.registry.cursor() as cr:
            cr.execute(
                "SELECT rate, fetched_at FROM payment_bsv_rate WHERE source = %s AND currency = %s "
                "AND fetched_at > %s", (source, code, now - timedelta(seconds=REUSE_SECONDS)))
            row = cr.fetchone()
        if not row:
            return None
        return (Decimal(row[0]) if row[0] else None), row[1]

    @api.model
    def _store(self, source, code, rate, now):
        """Keep a rate, or None for "no rate for this currency", for 60 seconds. Written on a
        separate cursor, so two checkouts at once never fight over the row."""
        with self.env.registry.cursor() as cr:
            cr.execute(
                "INSERT INTO payment_bsv_rate (source, currency, rate, fetched_at, create_date, "
                "write_date) VALUES (%(s)s, %(c)s, %(r)s, %(t)s, %(t)s, %(t)s) "
                "ON CONFLICT (source, currency) DO UPDATE SET rate = EXCLUDED.rate, "
                "fetched_at = EXCLUDED.fetched_at, write_date = EXCLUDED.write_date",
                {"s": source, "c": code, "r": "" if rate is None else str(rate), "t": now},
            )
        self.env.invalidate_all()

    @api.model
    def _source_rate(self, provider, source, code):
        """The rate of one source for a currency, with no spread: `(rate, fetched_at, answered)`.

        `answered` is True when the source gave an answer (a rate, or "no rate for this
        currency"). Both are kept for 60 seconds. A currency outside the list a source
        documents has no rate there, with no call. A missing service, an error, a pause or a
        used budget is no answer.
        """
        known = SOURCE_CURRENCIES.get(source)
        if known is not None and code.lower() not in known:
            return None, None, True
        now = fields.Datetime.now()
        cached = self._cached(source, code, now)
        if cached is not None:
            return (cached[0], cached[1] if cached[0] is not None else None, True)
        service = self.env["payment.bsv.service"].sudo().search(
            [("code", "=", SOURCE_SERVICES[source]), ("active", "=", True)], limit=1)
        if not service:
            return None, None, False
        ok, value = service._ask(lambda s: s._read_client().exchange_rate(code))
        if not ok:
            return None, None, False
        self._store(source, code, value, now)
        if value is None:
            return None, None, True
        return value, now, True

    @api.model
    def get_rate_info(self, provider, currency_code, key_set=None):
        """Rate a sale uses, with where it came from: `(rate, source, fetched_at)`.

        CoinGecko is asked first, then BananaBlocks. A result of 0 or less, or no source with
        a rate, gives `(None, None, None)`. No call goes out before a wallet key is set up.
        A refund passes `key_set`: the payment's own key proves that one was set up.
        """
        provider = provider.sudo()
        has_key = bool(provider.bsv_key_id) if key_set is None else bool(key_set)
        if provider.code != "bsv" or not has_key or not isinstance(currency_code, str):
            return None, None, None
        code = currency_code.strip().upper()
        for source in RATE_ORDER:
            rate, fetched_at, _answered = self._source_rate(provider, source, code)
            if rate is None:
                continue
            if rate <= 0:
                return None, None, None
            return rate, source, fetched_at
        return None, None, None

    @api.model
    def currency_unquoted(self, provider, currency_code):
        """Whether the currency is known to have no rate: every source answered, none has one.

        A source that gives no answer (error, pause, used budget) leaves it unknown, so the
        answer is False and the payment method stays shown.
        """
        provider = provider.sudo()
        if provider.code != "bsv" or not provider.bsv_key_id or not isinstance(currency_code, str):
            return False
        code = currency_code.strip().upper()
        for source in RATE_ORDER:
            rate, _fetched_at, answered = self._source_rate(provider, source, code)
            if not answered:
                return False
            if rate is not None:
                # The first source with a rate decides, as in `get_rate_info`.
                return rate <= 0
        return True

    @api.model
    def get_rate(self, provider, currency_code):
        """Rate a sale uses in `currency_code` per 1 BSV, or None when there is none."""
        return self.get_rate_info(provider, currency_code)[0]

    @api.model
    def _gc_old_rates(self):
        """Delete rates older than one day (the daily step)."""
        old = self.sudo().search([("fetched_at", "<", fields.Datetime.now() - timedelta(days=1))])
        count = len(old)
        old.unlink()
        return count
