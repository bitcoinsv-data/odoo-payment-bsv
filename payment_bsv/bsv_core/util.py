"""Small shared helpers: hashes, hex and variable-length integers."""

import hashlib

from .errors import ParseError
from ._vendor.ripemd160 import ripemd160 as _ripemd160


def sha256(data):
    return hashlib.sha256(data).digest()


def sha256d(data):
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def hash160(data):
    """RIPEMD160(SHA256(data)) with the vendored RIPEMD160."""
    return _ripemd160(hashlib.sha256(data).digest())


def hmac_sha512(key, data):
    import hmac
    return hmac.new(key, data, hashlib.sha512).digest()


_HEX = frozenset("0123456789abcdefABCDEF")


def is_hex(text, length=None):
    """True for a str of hex digits (even length); `length` counts hex characters."""
    if not isinstance(text, str) or not text or len(text) % 2:
        return False
    if length is not None and len(text) != length:
        return False
    return all(ch in _HEX for ch in text)


def hex_to_bytes(text, what="value"):
    if not is_hex(text):
        raise ParseError("%s is not hex" % what, "not hex")
    return bytes.fromhex(text)


def display_hash(raw32):
    """Hash bytes in internal order to the byte-reversed hex used for txids."""
    return raw32[::-1].hex()


def internal_hash(display_hex):
    return bytes.fromhex(display_hex)[::-1]


class Reader(object):
    """Sequential reader over bytes that raises ParseError when data runs out."""

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def remaining(self):
        return len(self.data) - self.pos

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise ParseError("data ends too early", "truncated")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def uint(self, size):
        return int.from_bytes(self.take(size), "little")

    def varint(self):
        first = self.take(1)[0]
        if first < 0xFD:
            return first
        if first == 0xFD:
            return self.uint(2)
        if first == 0xFE:
            return self.uint(4)
        return self.uint(8)


def write_varint(value):
    if value < 0xFD:
        return bytes([value])
    if value <= 0xFFFF:
        return b"\xfd" + value.to_bytes(2, "little")
    if value <= 0xFFFFFFFF:
        return b"\xfe" + value.to_bytes(4, "little")
    return b"\xff" + value.to_bytes(8, "little")
