"""Raw transaction parsing, txid, coinbase test and Extended Format (BRC-30)."""

import collections

from .errors import CoreError, ParseError, TooLarge
from .util import Reader, display_hash, internal_hash, is_hex, sha256d, write_varint

MAX_RAW_BYTES = 1000000
MAX_EF_INPUTS = 50
EF_MARKER = bytes.fromhex("0000000000ef")

TxInput = collections.namedtuple("TxInput", "prev_txid vout script_sig sequence")
TxOutput = collections.namedtuple("TxOutput", "satoshis script")
Tx = collections.namedtuple("Tx", "version inputs outputs locktime raw")


def txid(raw):
    """Double SHA-256 of the raw bytes, reversed, as lowercase hex."""
    return display_hash(sha256d(raw))


def parse(raw):
    """Parse a raw transaction given as bytes. Raises ParseError or TooLarge."""
    if not raw:
        raise ParseError("No transaction data.", "no data")
    if len(raw) > MAX_RAW_BYTES:
        raise TooLarge("The raw transaction is larger than 1,000,000 bytes.",
                       "raw transaction is larger than 1,000,000 bytes")
    rd = Reader(raw)
    version = rd.uint(4)
    count = rd.varint()
    # Every input takes at least 41 bytes: stop early on a huge count.
    if count * 41 > rd.remaining():
        raise ParseError("The transaction data ends too early.", "truncated")
    inputs = []
    for _ in range(count):
        prev = display_hash(rd.take(32))
        vout = rd.uint(4)
        script = rd.take(rd.varint())
        inputs.append(TxInput(prev, vout, script, rd.uint(4)))
    count = rd.varint()
    if count * 9 > rd.remaining():
        raise ParseError("The transaction data ends too early.", "truncated")
    outputs = []
    for _ in range(count):
        sats = rd.uint(8)
        outputs.append(TxOutput(sats, rd.take(rd.varint())))
    locktime = rd.uint(4)
    if rd.remaining():
        raise ParseError("The transaction has extra bytes at the end.", "trailing bytes")
    return Tx(version, tuple(inputs), tuple(outputs), locktime, bytes(raw))


def parse_hex(text):
    """Parse a raw transaction given as hex text."""
    if not isinstance(text, str) or not text:
        raise ParseError("No transaction data.", "no data")
    text = text.strip()
    if not text:
        raise ParseError("No transaction data.", "no data")
    if not is_hex(text):
        raise ParseError("The transaction is not hex.", "not hex")
    if len(text) > 2 * MAX_RAW_BYTES:
        raise TooLarge("The raw transaction is larger than 1,000,000 bytes.",
                       "raw transaction is larger than 1,000,000 bytes")
    return parse(bytes.fromhex(text))


def tx_id(tx):
    return txid(tx.raw)


def is_coinbase(tx):
    """One input whose outpoint is 32 zero bytes with index 0xFFFFFFFF."""
    if len(tx.inputs) != 1:
        return False
    only = tx.inputs[0]
    return only.prev_txid == "00" * 32 and only.vout == 0xFFFFFFFF


def to_extended_format(tx, parents, max_inputs=MAX_EF_INPUTS):
    """Serialize `tx` in Extended Format.

    `parents` is a list of raw parent transactions (bytes or hex) or of
    `{"txid": ..., "raw_hex": ...}` dicts. A parent is used only when its own
    double SHA-256 equals the input's outpoint txid, whatever txid it is listed
    under. Raises TooLarge for more than `max_inputs` inputs (50 unless the caller
    passes another number, or None for no limit) and CoreError when a parent
    or one of its outputs is missing. Returns bytes.
    """
    if max_inputs is not None and len(tx.inputs) > max_inputs:
        raise TooLarge("More than 50 inputs.", "more than 50 inputs")
    by_hash = {}
    claimed = set()
    for item in parents:
        if isinstance(item, dict):
            if isinstance(item.get("txid"), str):
                claimed.add(item["txid"].lower())
            item = item.get("raw_hex")
        if isinstance(item, str):
            if not is_hex(item):
                continue
            item = bytes.fromhex(item)
        if not isinstance(item, (bytes, bytearray)) or not item:
            continue
        by_hash.setdefault(txid(bytes(item)), bytes(item))
    parsed = {}
    out = [tx.version.to_bytes(4, "little"), EF_MARKER, write_varint(len(tx.inputs))]
    for txin in tx.inputs:
        raw_parent = by_hash.get(txin.prev_txid)
        if raw_parent is None:
            if txin.prev_txid in claimed:
                raise CoreError("A parent transaction does not match its txid.",
                                "parent hash mismatch")
            raise CoreError("A parent transaction is missing.", "parent missing")
        if txin.prev_txid not in parsed:
            parsed[txin.prev_txid] = parse(raw_parent)
        parent = parsed[txin.prev_txid]
        if txin.vout >= len(parent.outputs):
            raise CoreError("A parent transaction has no such output.", "parent output missing")
        spent = parent.outputs[txin.vout]
        out.append(internal_hash(txin.prev_txid))
        out.append(txin.vout.to_bytes(4, "little"))
        out.append(write_varint(len(txin.script_sig)) + txin.script_sig)
        out.append(txin.sequence.to_bytes(4, "little"))
        out.append(spent.satoshis.to_bytes(8, "little"))
        out.append(write_varint(len(spent.script)) + spent.script)
    out.append(write_varint(len(tx.outputs)))
    for txout in tx.outputs:
        out.append(txout.satoshis.to_bytes(8, "little"))
        out.append(write_varint(len(txout.script)) + txout.script)
    out.append(tx.locktime.to_bytes(4, "little"))
    return b"".join(out)
