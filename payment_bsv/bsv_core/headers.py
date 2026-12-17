"""Block headers: parsing, target range, proof of work, floors, chain work."""

import collections

from .errors import HeaderError, ParseError
from .util import display_hash, sha256d

HEADER_SIZE = 80
POW_LIMIT_BITS = 0x1D00FFFF
# The live difficulty seen on 2026-12-06; the main network never goes 256 x below it.
ABSOLUTE_FLOOR_BITS = 0x1816DB02
ABSOLUTE_FLOOR_FACTOR = 256
RELATIVE_WINDOW = 144
RELATIVE_FACTOR = 4
MTP_SPAN = 11

Header = collections.namedtuple(
    "Header", "version prev_hash merkle_root time bits nonce hash raw")


def _compact(bits):
    """Decode compact bits like the node: returns (target, negative, overflow)."""
    size = bits >> 24
    word = bits & 0x007FFFFF
    if size <= 3:
        word >>= 8 * (3 - size)
        target = word
    else:
        target = word << (8 * (size - 3))
    negative = word != 0 and (bits & 0x00800000) != 0
    overflow = word != 0 and (size > 34 or (word > 0xFF and size > 33)
                              or (word > 0xFFFF and size > 32))
    return target, negative, overflow


POW_LIMIT = _compact(POW_LIMIT_BITS)[0]
ABSOLUTE_FLOOR_TARGET = ABSOLUTE_FLOOR_FACTOR * _compact(ABSOLUTE_FLOOR_BITS)[0]


def bits_to_target(bits):
    """Target of compact `bits`, after the range check of the node.

    Refuses a target that is negative, zero, overflowing or above the
    proof-of-work limit (reason `bad_bits`).
    """
    target, negative, overflow = _compact(bits)
    if negative or overflow or target == 0 or target > POW_LIMIT:
        raise HeaderError("The header has an invalid difficulty target.", "bad_bits")
    return target


def parse_header(raw):
    if isinstance(raw, str):
        try:
            raw = bytes.fromhex(raw)
        except ValueError:
            raise ParseError("The header is not hex.", "not hex")
    if len(raw) != HEADER_SIZE:
        raise ParseError("A block header has 80 bytes.", "bad length")
    return Header(int.from_bytes(raw[0:4], "little"), display_hash(raw[4:36]),
                  display_hash(raw[36:68]), int.from_bytes(raw[68:72], "little"),
                  int.from_bytes(raw[72:76], "little"), int.from_bytes(raw[76:80], "little"),
                  display_hash(sha256d(raw)), bytes(raw))


def target_of(header):
    return bits_to_target(header.bits)


def hash_as_number(header):
    return int(header.hash, 16)


def chain_work(target):
    """Work of one header: floor(2^256 / (target + 1))."""
    return (1 << 256) // (target + 1)


def header_work(header):
    return chain_work(target_of(header))


def median_target(targets):
    """Median of a list of targets (two middle values are averaged, rounded down)."""
    ordered = sorted(targets)
    n = len(ordered)
    if n % 2:
        return ordered[n // 2]
    return (ordered[n // 2 - 1] + ordered[n // 2]) // 2


def median_time_past(headers):
    """Median time of the last 11 headers of the list (the list ends at the tip)."""
    times = sorted(h.time for h in headers[-MTP_SPAN:])
    return times[len(times) // 2]


def check_headers(headers, network, mode="full", prev=None, below_targets=()):
    """Check a list of headers in order. Raises HeaderError (with `index`).

    Rules for each header: 1 compact target range; 2 proof of work (mode `full`
    only; `floor_only` skips it); 3 linkage to the header before it (to `prev`,
    the stored header just below, for the first one when given); 4 main only,
    absolute floor; 5 main only, relative floor from the 145th header on:
    target at most 4 x the median of the 144 targets below it. `below_targets`
    are the targets of the stored headers below the list, oldest first.
    The test network keeps rules 1 to 3 only.
    """
    if mode not in ("full", "floor_only"):
        raise ValueError("mode must be full or floor_only")
    window = list(below_targets)[-RELATIVE_WINDOW:]
    prev_hash = prev.hash if prev is not None else None
    for index, header in enumerate(headers):
        try:
            target = bits_to_target(header.bits)
        except HeaderError as exc:
            exc.index = index
            raise
        if mode == "full" and hash_as_number(header) > target:
            raise HeaderError("The header does not have enough proof of work.", "pow", index)
        if prev_hash is not None and header.prev_hash != prev_hash:
            raise HeaderError("The header does not link to the one before it.", "link", index)
        if network == "main":
            if target > ABSOLUTE_FLOOR_TARGET:
                raise HeaderError("The difficulty is below the allowed floor.",
                                  "absolute_floor", index)
            if len(window) >= RELATIVE_WINDOW and \
                    target > RELATIVE_FACTOR * median_target(window[-RELATIVE_WINDOW:]):
                raise HeaderError("The difficulty fell too fast.", "relative_floor", index)
        window.append(target)
        if len(window) > RELATIVE_WINDOW:
            del window[0]
        prev_hash = header.hash
    return True


def branch_work(headers):
    """Sum of the work of a list of headers."""
    return sum(header_work(h) for h in headers)


def compare_branches(stored, branch):
    """Reorg decision: `(accepted, stored_work, branch_work)`.

    The new branch wins only with strictly more work. Both lists hold the
    headers above the fork.
    """
    stored_work = branch_work(stored)
    new_work = branch_work(branch)
    return new_work > stored_work, stored_work, new_work


def accept_branch(stored, branch):
    """Reorg rule: accept the new branch only with strictly more work.

    Returns `(stored_work, branch_work)` when accepted and raises HeaderError
    with reason `not_more_work` otherwise.
    """
    accepted, stored_work, new_work = compare_branches(stored, branch)
    if not accepted:
        raise HeaderError("The new branch does not have more work.", "not_more_work")
    return stored_work, new_work
