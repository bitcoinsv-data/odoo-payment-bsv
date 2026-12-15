"""Base58 and Base58Check (the alphabet and checksum of Bitcoin addresses)."""

from .errors import ParseError
from .util import sha256d

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
MAX_CHECK_LEN = 111
_INDEX = {ch: i for i, ch in enumerate(ALPHABET)}


def encode(data):
    number = int.from_bytes(data, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = ALPHABET[rem] + out
    zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * zeros + out


def decode(text):
    if not isinstance(text, str):
        raise ParseError("Base58 text expected", "bad character")
    number = 0
    for ch in text:
        digit = _INDEX.get(ch)
        if digit is None:
            raise ParseError("Character outside the Base58 alphabet", "bad character")
        number = number * 58 + digit
    zeros = len(text) - len(text.lstrip("1"))
    body = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return b"\x00" * zeros + body


def encode_check(payload):
    return encode(payload + sha256d(payload)[:4])


def decode_check(text, max_len=MAX_CHECK_LEN):
    """Return the payload without its 4-byte checksum.

    Raises ParseError with reason `bad character`, `bad length` (shorter than
    the checksum) or `bad checksum`.
    """
    if isinstance(text, str) and len(text) > max_len:
        raise ParseError("Base58Check text is too long", "too_long")
    raw = decode(text)
    if len(raw) < 4:
        raise ParseError("Base58Check text is too short", "bad length")
    payload, check = raw[:-4], raw[-4:]
    if sha256d(payload)[:4] != check:
        raise ParseError("Base58Check checksum does not match", "bad checksum")
    return payload
