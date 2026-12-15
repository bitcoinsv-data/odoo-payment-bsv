"""Parsers for the two rate answers."""

import json
from decimal import Decimal, InvalidOperation

from .errors import ParseError

BANANABLOCKS_CURRENCIES = ("usd", "eur", "gbp", "cad", "aud", "jpy", "cny")
COINGECKO_ID = "bitcoin-cash-sv"
RATE_EXPONENT_LIMIT = 40


def _load(body):
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            raise ParseError("The rate answer is not text.", "not_json")
    try:
        return json.loads(body, parse_float=Decimal)
    except (ValueError, TypeError, RecursionError):
        raise ParseError("The rate answer is not JSON.", "not_json")


def _to_rate(value):
    """A rate must be a finite Decimal above 0. Strings are accepted, floats never occur."""
    if isinstance(value, bool) or value is None:
        raise ParseError("The rate is not a number.", "bad_rate")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ParseError("The rate is not a number.", "bad_rate")
    if not number.is_finite() or number <= 0:
        raise ParseError("The rate is not above 0.", "bad_rate")
    if not -RATE_EXPONENT_LIMIT <= number.adjusted() <= RATE_EXPONENT_LIMIT:
        raise ParseError("The rate is out of range.", "bad_rate")
    return number


def parse_coingecko(body, currency):
    """`{"bitcoin-cash-sv": {"eur": 12.3}}`. A missing currency means no rate (None)."""
    data = _load(body)
    if not isinstance(data, dict):
        raise ParseError("The rate answer is not an object.", "not_object")
    coin = data.get(COINGECKO_ID)
    if not isinstance(coin, dict):
        return None
    value = coin.get(currency.lower())
    if value is None:
        return None
    return _to_rate(value)


def parse_bananablocks(body, currency):
    """`{"currency": "EUR", "rate": 12.3, "updated_at": ...}`. Others than the seven are None."""
    if currency.lower() not in BANANABLOCKS_CURRENCIES:
        return None
    data = _load(body)
    if not isinstance(data, dict) or "rate" not in data:
        raise ParseError("The rate answer has no rate.", "missing_field")
    if "currency" in data and str(data["currency"]).upper() != currency.upper():
        return None
    return _to_rate(data["rate"])
