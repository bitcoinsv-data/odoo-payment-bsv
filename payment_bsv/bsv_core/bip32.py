"""Extended public keys (BIP 32): parsing, public child derivation, receive keys.

Only public keys exist in this module. An extended private key is refused
without its text ever appearing in a message.
"""

import collections

from . import base58
from . import _vendor
from .errors import BadKey, ParseError, PrivateKeyRefused
from .util import hash160, hmac_sha512

VERSION_XPUB = bytes.fromhex("0488B21E")
VERSION_TPUB = bytes.fromhex("043587CF")
VERSION_XPRV = bytes.fromhex("0488ADE4")
VERSION_TPRV = bytes.fromhex("04358394")

_NETWORK_OF_VERSION = {VERSION_XPUB: "main", VERSION_TPUB: "test"}
_VERSION_OF_NETWORK = {"main": VERSION_XPUB, "test": VERSION_TPUB}

ExtendedKey = collections.namedtuple(
    "ExtendedKey", "network depth parent_fingerprint child_number chain_code pubkey")


def _curve():
    return _vendor._load_secp256k1()


def _point(pubkey):
    """Decode a 33-byte compressed key to a point, or return None."""
    if len(pubkey) != 33 or pubkey[0] not in (2, 3):
        return None
    curve = _curve()
    try:
        return curve.GE.from_bytes(pubkey)
    except (AssertionError, ValueError):
        return None


def parse(text):
    """Parse an extended public key of any depth.

    Order of the checks (the first failure decides): text starting `xprv` or
    `tprv`; Base58Check; length 78; version bytes; public key prefix and curve
    point; at depth 0 a zero parent fingerprint and child number. A key of another
    depth is accepted: the 10-address check at setup is where a wrong key is caught.
    """
    if not isinstance(text, str):
        raise BadKey("Extended key text expected", "bad checksum")
    if text.startswith("xprv") or text.startswith("tprv"):
        raise PrivateKeyRefused()
    try:
        raw = base58.decode_check(text)
    except ParseError as exc:
        reason = {"bad character": "bad base58 character",
                  "too_long": "bad length"}.get(exc.reason, "bad checksum")
        raise BadKey("This is not a valid extended public key.", reason)
    if len(raw) != 78:
        raise BadKey("This is not a valid extended public key.", "bad length")
    version = raw[0:4]
    if version in (VERSION_XPRV, VERSION_TPRV):
        raise PrivateKeyRefused()
    if version not in _NETWORK_OF_VERSION:
        raise BadKey("This extended key type is not supported.", "unknown version")
    pubkey = raw[45:78]
    if pubkey[0] not in (2, 3):
        raise BadKey("This is not a valid extended public key.", "bad public key prefix")
    if _point(pubkey) is None:
        raise BadKey("This is not a valid extended public key.",
                     "public key is not a point on the curve")
    key = ExtendedKey(_NETWORK_OF_VERSION[version], raw[4], raw[5:9],
                      int.from_bytes(raw[9:13], "big"), raw[13:45], pubkey)
    if key.depth == 0:
        if key.parent_fingerprint != b"\x00\x00\x00\x00":
            raise BadKey("This is not a valid extended public key.",
                         "depth 0 with non-zero parent fingerprint")
        if key.child_number != 0:
            raise BadKey("This is not a valid extended public key.",
                         "depth 0 with non-zero child number")
    return key


def serialize(key):
    """Base58Check text of an extended public key."""
    payload = (_VERSION_OF_NETWORK[key.network] + bytes([key.depth])
               + key.parent_fingerprint + key.child_number.to_bytes(4, "big")
               + key.chain_code + key.pubkey)
    return base58.encode_check(payload)


def fingerprint(key):
    """First 4 bytes of HASH160 of the key's public key."""
    return hash160(key.pubkey)[:4]


def ckd_pub(parent, index):
    """Non-hardened public child key (BIP 32 CKDpub)."""
    if not isinstance(index, int) or index < 0 or index >= 2 ** 31:
        raise BadKey("Only non-hardened children can be derived.", "bad index")
    curve = _curve()
    digest = hmac_sha512(parent.chain_code, parent.pubkey + index.to_bytes(4, "big"))
    left = int.from_bytes(digest[:32], "big")
    if left >= curve.GE.ORDER:
        raise BadKey("This child key cannot be derived.", "invalid child")
    point = left * curve.G + _point(parent.pubkey)
    if point.infinity:
        raise BadKey("This child key cannot be derived.", "invalid child")
    return ExtendedKey(parent.network, min(parent.depth + 1, 255), fingerprint(parent),
                       index, digest[32:], point.to_bytes_compressed())


def receive_pubkey(key, index):
    """Public key of receive address `index`: child 0, then child `index`."""
    return ckd_pub(ckd_pub(key, 0), index).pubkey
