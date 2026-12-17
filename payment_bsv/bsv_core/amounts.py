"""Prices, tolerance, outcomes and refund amounts. Exact fractions, never floats."""

from decimal import Decimal, ROUND_CEILING, ROUND_HALF_EVEN
from fractions import Fraction

from .errors import CoreError

COIN = 100000000
MAX_EXPONENT = 1000


def _frac(value, what):
    if isinstance(value, float):
        raise CoreError("%s must not be a binary float." % what, "bad amount")
    try:
        if isinstance(value, str):
            value = Decimal(value)
        if isinstance(value, Decimal) and value.is_finite() \
                and abs(value.adjusted()) > MAX_EXPONENT:
            raise CoreError("%s is out of range." % what, "bad amount")
        number = Fraction(value)
    except (ValueError, ArithmeticError, TypeError):
        raise CoreError("%s is not a number." % what, "bad amount")
    return number


def _rate(rate):
    value = _frac(rate, "The rate")
    if value <= 0:
        raise CoreError("The rate must be greater than 0.", "bad rate")
    return value


def _ceil(value):
    return -((-value.numerator) // value.denominator)


def sats_for(fiat, rate):
    """Satoshis for a fiat amount at `rate` (fiat per BSV), rounded up, at least 1."""
    value = _frac(fiat, "The amount") * COIN / _rate(rate)
    return max(1, _ceil(value))


def threshold_sats(fiat, rate, tolerance):
    """Smallest amount that counts as paid in full: tolerance applied to the fiat price."""
    tol = _frac(tolerance, "The tolerance")
    if tol < 0 or tol > 100:
        raise CoreError("The tolerance must be between 0 and 100.", "bad tolerance")
    value = _frac(fiat, "The amount") * (100 - tol) / 100 * COIN / _rate(rate)
    return max(1, _ceil(value))


def outcome(received_sats, expected_sats, threshold):
    """`unpaid`, `paid_over`, `paid_partial` or `paid`. Paid over compares with expected."""
    if received_sats <= 0:
        return "unpaid"
    if received_sats > expected_sats:
        return "paid_over"
    if received_sats < threshold:
        return "paid_partial"
    return "paid"


def round_half_even(value):
    """Round a Decimal, int or Fraction to a whole number, halves to the even one."""
    return int(round(_frac(value, "The value")))


def fiat_value(sats, rate, decimals):
    """Fiat value of `sats` at `rate`, rounded to `decimals` places, halves to even."""
    value = Fraction(sats) * _rate(rate) / COIN
    scale = 10 ** decimals
    return Decimal(round(value * scale)).scaleb(-decimals)


def sats_at_current_rate(fiat, rate):
    """Satoshis for a fiat amount at today's rate, halves to even (refund option)."""
    return max(0, round_half_even(_frac(fiat, "The amount") * COIN / _rate(rate)))


def bsv_to_sats(amount):
    """Whole satoshis of a BSV amount with at most 8 decimals; None when it has more."""
    value = _frac(amount, "The amount") * COIN
    if value.denominator != 1:
        return None
    return int(value)


def apply_deduction(sats, percent):
    """`sats - sats x percent / 100`, halves to even. `percent` is 0 to 100."""
    pct = _frac(percent, "The percentage")
    if pct < 0 or pct > 100:
        raise CoreError("Percentage must be a numeric value between 0 and 100", "bad percent")
    return round_half_even(_frac(sats, "The amount") * (100 - pct) / 100)
