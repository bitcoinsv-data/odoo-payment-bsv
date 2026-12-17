"""Broadcaster (ARC) double-spend check: requests and the verdict table."""

import collections

from .errors import CoreError, ServiceError
from .services import CONNECT_TIMEOUT, JSON_MAX_BYTES, READ_TIMEOUT, check_txid, parse_json

Reply = collections.namedtuple("Reply", "method status headers body")
Verdict = collections.namedtuple(
    "Verdict", "double_spend_state resubmit reread_policy module_error competing_txs submits_after retry_after")

ACCEPTED = frozenset(["SEEN_ON_NETWORK", "SEEN_MULTIPLE_NODES", "MINED", "IMMUTABLE"])
PENDING = frozenset(["RECEIVED", "SENT_TO_NETWORK", "ACCEPTED_BY_NETWORK", "PENDING_RETRY",
                     "STUMP_PROCESSING", "UNKNOWN"])
MAX_SUBMITS = 3
MAX_GET_404_SUBMITS = 2
DEFAULT_RETRY_AFTER = 60


def _body_dict(body):
    try:
        data = parse_json(body) if body else {}
    except CoreError:
        return {}
    return data if isinstance(data, dict) else {}


def _lower_headers(headers):
    return dict((k.lower(), v) for k, v in (headers or {}).items())


def _send(transport, method, url, headers, body):
    status, answer_headers, answer = transport(
        method, url, headers, body, CONNECT_TIMEOUT, READ_TIMEOUT, JSON_MAX_BYTES)
    return Reply(method, status, _lower_headers(answer_headers), _body_dict(answer))


def submit_ef(transport, base_url, ef_hex):
    """`POST {base}/tx` with the Extended Format hex as text. Any HTTP status is returned."""
    return _send(transport, "POST", base_url.rstrip("/") + "/tx",
                 {"Content-Type": "text/plain", "Accept": "application/json"},
                 ef_hex.encode("ascii"))


def get_status(transport, base_url, txid):
    """`GET {base}/tx/{txid}`. Any HTTP status is returned."""
    return _send(transport, "GET", base_url.rstrip("/") + "/tx/" + check_txid(txid),
                 {"Accept": "application/json"}, None)


def get_policy(transport, base_url):
    """`GET {base}/policy` as a dict. Raises ServiceError for any status but 200."""
    status, headers, answer = transport(
        "GET", base_url.rstrip("/") + "/policy", {"Accept": "application/json"}, None,
        CONNECT_TIMEOUT, READ_TIMEOUT, JSON_MAX_BYTES)
    if status != 200:
        raise ServiceError(status, None)
    data = parse_json(answer)
    if not isinstance(data, dict):
        raise ServiceError(status, None, "The policy answer is not an object.")
    return data


def _retry_after(headers):
    try:
        return min(max(int(str(headers.get("retry-after")).strip()), 1), 3600)
    except (TypeError, ValueError):
        return None


def _tx_status_state(body):
    """Map the `txStatus` of an answer body to a `double_spend_state`."""
    tx_status = body.get("txStatus")
    if not isinstance(tx_status, str):
        return "pending"
    if tx_status in ACCEPTED:
        return "accepted"
    if tx_status == "DOUBLE_SPEND_ATTEMPTED":
        return "conflict"
    if tx_status == "REJECTED":
        if str(body.get("extraInfo") or "").startswith("no network verdict"):
            return "unavailable"
        return "conflict"
    return "pending"


def verdict(reply, double_spend_submits_before=0, prior_460_count=0):
    """Map a Broadcaster reply to the double-spend state.

    Returns `Verdict(double_spend_state, resubmit, reread_policy, module_error,
    competing_txs, submits_after, retry_after)`. A `POST` adds 1 to the submit
    count; a `GET` does not.
    """
    is_post = reply.method == "POST"
    after = double_spend_submits_before + (1 if is_post else 0)
    body = reply.body if isinstance(reply.body, dict) else {}
    retry_after = _retry_after(_lower_headers(reply.headers))
    state, resubmit, reread, error = "pending", False, False, False
    competing = None

    if is_post and reply.status == 202 or not is_post and reply.status == 200:
        state = _tx_status_state(body)
        if state == "conflict":
            competing = body.get("competingTxs") or None
    elif is_post and reply.status == 400:
        code = body.get("status")
        if code == 460:
            if prior_460_count == 0:
                state, resubmit, reread = "pending", True, True
            else:
                state, error = "unavailable", True
        elif code == 476:
            state, resubmit = "pending", after < MAX_SUBMITS
        else:
            state = "conflict"
    elif is_post and reply.status in (503, 429):
        state, resubmit = "pending", after < MAX_SUBMITS
    elif not is_post and reply.status == 404:
        if double_spend_submits_before < MAX_GET_404_SUBMITS:
            state, resubmit = "pending", True
        else:
            state = "unavailable"
    return Verdict(state, resubmit, reread, error, competing, after, retry_after)
