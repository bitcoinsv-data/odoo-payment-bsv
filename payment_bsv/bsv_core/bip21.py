"""Payment URIs (BIP 21) for Bitcoin SV."""

from .errors import CoreError


def format_amount(sats):
    """Amount text with 8 decimals, a dot and no grouping, from whole satoshis."""
    if isinstance(sats, bool) or not isinstance(sats, int) or sats < 0:
        raise CoreError("The amount must be a whole number of satoshis.", "bad amount")
    return "%d.%08d" % (sats // 100000000, sats % 100000000)


def payment_uri(address, sats):
    return "bitcoin:%s?sv&amount=%s" % (address, format_amount(sats))


def address_only(address):
    return address
