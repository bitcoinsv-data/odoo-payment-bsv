"""P2PKH addresses and locking scripts."""

from . import base58
from .errors import BadKey, ParseError
from .util import hash160

ADDRESS_MAX_LEN = 35
VERSION = {"main": 0x00, "test": 0x6F}


def _version(network):
    try:
        return VERSION[network]
    except KeyError:
        raise ValueError("network must be main or test")


def address_from_hash160(h160, network):
    return base58.encode_check(bytes([_version(network)]) + h160)


def address_from_pubkey(pub33, network):
    if len(pub33) != 33 or pub33[0] not in (2, 3):
        raise BadKey("A compressed public key is needed.", "bad public key prefix")
    return address_from_hash160(hash160(pub33), network)


def _decode(address):
    if isinstance(address, str) and len(address) > ADDRESS_MAX_LEN:
        raise ParseError("This is not a valid address.", "bad length")
    return base58.decode_check(address)


def script_for_hash160(h160):
    return b"\x76\xa9\x14" + h160 + b"\x88\xac"


def script_for_address(address, network=None):
    """Locking script of an address. With `network`, the version byte is checked too."""
    if network is None:
        payload = _decode(address)
        if len(payload) != 21:
            raise ParseError("This is not a valid address.", "bad length")
        return script_for_hash160(payload[1:])
    return script_for_hash160(parse_address(address, network))


def parse_address(address, network):
    """Return the 20-byte HASH160 of a P2PKH address of `network`.

    Raises ParseError with reason `bad character`, `bad checksum`, `bad length`
    or `wrong version`.
    """
    payload = _decode(address)
    if len(payload) != 21:
        raise ParseError("This is not a valid address.", "bad length")
    if payload[0] != _version(network):
        raise ParseError("This address is for another network.", "wrong version")
    return payload[1:]
