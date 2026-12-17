"""TSC Merkle proofs: parse, fold to a root, compare with a header."""

import collections
import json

from .errors import ParseError, ProofError
from .util import display_hash, internal_hash, is_hex, sha256d

MAX_NODES = 64

Folded = collections.namedtuple("Folded", "root index target target_type")


def parse_proof(proof):
    """Return the proof as a dict. `proof` is a dict or the raw answer (str or bytes)."""
    if isinstance(proof, (bytes, bytearray)):
        try:
            proof = bytes(proof).decode("utf-8")
        except UnicodeDecodeError:
            raise ParseError("The answer is not text.", "not_json")
    if isinstance(proof, str):
        try:
            proof = json.loads(proof)
        except (ValueError, RecursionError):
            raise ParseError("The answer is not JSON.", "not_json")
    if not isinstance(proof, dict):
        raise ParseError("The proof is not a JSON object.", "not_object")
    return proof


def fold(proof, txid):
    """Fold a TSC proof for `txid` to a Merkle root.

    Returns `Folded(root, index, target, target_type)`; `root` is display-order
    hex, `index` the proven position in the block (0 is the coinbase position).
    Raises ParseError for a malformed answer and ProofError for a proof that
    does not prove the txid.
    """
    proof = parse_proof(proof)
    for field in ("index", "txOrId", "target", "nodes"):
        if field not in proof:
            raise ParseError("The proof has no %s." % field, "missing_field")
    index = proof["index"]
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ParseError("The proof index is not a whole number.", "bad_index")
    nodes = proof["nodes"]
    if not isinstance(nodes, list):
        raise ParseError("The proof nodes are not a list.", "bad_nodes")
    if len(nodes) > MAX_NODES:
        raise ParseError("The proof has too many nodes.", "too_many_nodes")
    for node in nodes:
        if node != "*" and not (isinstance(node, str) and len(node) == 64 and is_hex(node)):
            raise ParseError("A proof node is not 32 bytes of hex.", "bad_node")
    tx_or_id = proof["txOrId"]
    if not (isinstance(tx_or_id, str) and len(tx_or_id) == 64 and is_hex(tx_or_id)
            and tx_or_id.lower() == txid.lower()):
        raise ProofError("The proof is for another transaction.", "txid_mismatch")
    current = internal_hash(tx_or_id.lower())
    position = index
    for node in nodes:
        sibling = current if node == "*" else internal_hash(node.lower())
        if position % 2:
            if node == "*" or sibling == current:
                raise ProofError("A duplicate node is not allowed at an odd index.",
                                 "duplicate_at_odd_index")
            current = sha256d(sibling + current)
        else:
            current = sha256d(current + sibling)
        position //= 2
    if position != 0:
        raise ProofError("The proof index does not fit the proof.", "index_not_zero")
    target = proof["target"]
    if not isinstance(target, str):
        raise ParseError("The proof target is not text.", "missing_field")
    return Folded(display_hash(current), index, target.lower(), proof.get("targetType"))


def check_header(folded, header):
    """Compare a folded proof with a stored header. Raises ProofError on a mismatch."""
    if folded.root != header.merkle_root:
        raise ProofError("The proof does not fold to the Merkle root of the header.",
                         "root_mismatch")
    if folded.target_type == "merkleRoot":
        wanted = folded.root
    elif folded.target_type == "header":
        wanted = header.raw.hex()
    else:
        wanted = header.hash
    if folded.target != wanted:
        raise ProofError("The proof target does not match the header.", "root_mismatch")
    return True


def verify(proof, txid, header):
    """Parse, fold and compare with `header` in one call. Returns the proven index."""
    folded = fold(proof, txid)
    check_header(folded, header)
    return folded.index
