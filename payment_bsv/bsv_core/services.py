"""One client class per service family, built on an injected transport.

The transport is a function
`transport(method, url, headers, body, connect_timeout, read_timeout, max_bytes)`
that returns `(status, headers_lowercase, body_bytes)`, raises `TooLarge` once
`max_bytes` is passed and `ServiceError(0, None)` on a connection failure or a
timeout. The clients never log and return plain dicts, lists and strings.
"""

import json
import re

from . import rates
from .errors import CoreError, ParseError, ServiceError, TooLarge
from .util import is_hex

JSON_MAX_BYTES = 2000000
RAW_TX_MAX_BYTES = 2000002
HEADER_RANGE_MAX_BYTES = 161280
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
DEFAULT_RETRY_AFTER = 60
MAX_ADDRESSES = 20

_CODE = re.compile(r"^[A-Za-z0-9]{2,10}$")
_ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{20,40}$")
_TXID_TEXT = re.compile(r"[0-9A-Fa-f]{64}")
_NOT_FOUND = re.compile(r"not found", re.IGNORECASE)
UNRELIABLE_HEADER = "x-bb-unconfirmed-reliable"


def check_txid(txid):
    if not (isinstance(txid, str) and len(txid) == 64 and is_hex(txid)):
        raise CoreError("A transaction id has 64 hex characters.", "bad txid")
    return txid.lower()


def check_address(address):
    if not (isinstance(address, str) and _ADDRESS.match(address)):
        raise CoreError("This is not a valid address.", "bad address")
    return address


def check_code(code):
    if not (isinstance(code, str) and _CODE.match(code)):
        raise CoreError("This is not a valid currency code.", "bad currency")
    return code


def _retry_after(headers):
    value = (headers or {}).get("retry-after")
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER
    return min(max(seconds, 1), 3600)


def parse_json(body):
    """Parse an answer body to JSON. Raises ParseError."""
    try:
        return json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ParseError("The answer is not JSON.", "not_json")


def _hex_text(body):
    try:
        text = body.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ParseError("The answer is not hex.", "not hex")
    if text[:1] == '"' and text[-1:] == '"':
        text = text[1:-1]
    if not is_hex(text):
        raise ParseError("The answer is not hex.", "not hex")
    return text.lower()


class _Client(object):
    api_key_header = None

    def __init__(self, transport, base_url, api_key=None):
        self.transport = transport
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _headers(self, extra=None):
        headers = {"Accept": "application/json"}
        if self.api_key and self.api_key_header:
            headers[self.api_key_header] = self.api_key
        if extra:
            headers.update(extra)
        return headers

    def _call(self, method, path, body=None, extra_headers=None,
              max_bytes=JSON_MAX_BYTES, accept=(200,)):
        """Send a request. Returns `(status, headers, body)` for a status in `accept`."""
        status, headers, answer = self.transport(
            method, self.base_url + path, self._headers(extra_headers), body,
            CONNECT_TIMEOUT, READ_TIMEOUT, max_bytes)
        if status in accept:
            if answer is not None and len(answer) > max_bytes:
                raise TooLarge("The answer is too large.", "too large")
            return status, headers, answer
        if status == 413:
            raise TooLarge("The answer is too large.", "too large")
        if status in (429, 503):
            raise ServiceError(status, _retry_after(headers))
        raise ServiceError(status, None)

    def _get_json(self, path, accept=(200,)):
        status, headers, body = self._call("GET", path, accept=accept)
        return status, headers, (parse_json(body) if status == 200 else None)

    def _post_json(self, path, payload):
        body = json.dumps(payload).encode("utf-8")
        return self._call("POST", path, body, {"Content-Type": "application/json"})

    def _raw_tx(self, path):
        _, _, body = self._call("GET", path, max_bytes=RAW_TX_MAX_BYTES)
        return _hex_text(body)

    @staticmethod
    def _unwrap_proof(data):
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        return data


def _int(value, what):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ParseError("The answer has a bad %s." % what, "bad_field")
    return value


def _chain_info(data):
    if not isinstance(data, dict):
        raise ParseError("The answer is not an object.", "not_object")
    tip_hash = data.get("bestblockhash")
    if not (isinstance(tip_hash, str) and len(tip_hash) == 64 and is_hex(tip_hash)):
        raise ParseError("The answer has a bad block hash.", "bad_field")
    info = {"height": _int(data.get("blocks"), "height"), "hash": tip_hash.lower()}
    if data.get("mediantime") is not None:
        info["mediantime"] = _int(data.get("mediantime"), "median time")
    return info


def _woc_items(part, with_height):
    """Read one `{"result": [...], "error": ""}` part of a bulk history answer."""
    if part is None:
        return [], "", False
    if not isinstance(part, dict):
        raise ParseError("The history answer is malformed.", "bad_field")
    result = part.get("result")
    if result is None:
        result = []
    if not isinstance(result, list):
        raise ParseError("The history answer is malformed.", "bad_field")
    items = []
    for entry in result:
        if not isinstance(entry, dict):
            raise ParseError("The history answer is malformed.", "bad_field")
        txid = check_txid_parse(entry.get("tx_hash"))
        if with_height:
            items.append({"txid": txid, "height": _int(entry.get("height"), "height")})
        else:
            items.append(txid)
    error = part.get("error") or ""
    if not isinstance(error, str):
        error = str(error)
    return items, error, bool(part.get("nextPageToken"))


def check_txid_parse(value):
    if not (isinstance(value, str) and len(value) == 64 and is_hex(value)):
        raise ParseError("The answer has a bad transaction id.", "bad_field")
    return value.lower()


def _bulk_history(client, path, addresses, reliable_header_name=None):
    addresses = [check_address(a) for a in addresses]
    if not addresses or len(addresses) > MAX_ADDRESSES:
        raise CoreError("Ask for 1 to 20 addresses at a time.", "bad address count")
    _, headers, body = client._post_json(path, {"addresses": addresses})
    data = parse_json(body)
    if not isinstance(data, list):
        raise ParseError("The history answer is not a list.", "not_list")
    lowered = dict((str(k).lower(), v) for k, v in (headers or {}).items())
    flagged = bool(reliable_header_name) and \
        str(lowered.get(reliable_header_name, "")).strip().lower() == "false"
    result = {}
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("address"), str):
            raise ParseError("The history answer is malformed.", "bad_field")
        confirmed, c_err, c_more = _woc_items(item.get("confirmed"), True)
        unconfirmed, u_err, u_more = _woc_items(item.get("unconfirmed"), False)
        item_error = item.get("error")
        answered = (not item_error and isinstance(item.get("confirmed"), dict)
                    and not c_err)
        listed_unconfirmed = isinstance(item.get("unconfirmed"), dict)
        result[item["address"]] = {
            "answered": bool(answered),
            "confirmed": confirmed,
            "unconfirmed": unconfirmed,
            "confirmed_error": c_err,
            "unconfirmed_error": u_err,
            "unconfirmed_reliable": bool(answered and listed_unconfirmed
                                         and not u_err and not flagged),
            "next_page": c_more or u_more,
        }
    for address in addresses:
        if address not in result:
            result[address] = {
                "answered": False, "confirmed": [], "unconfirmed": [],
                "confirmed_error": "not answered", "unconfirmed_error": "not answered",
                "unconfirmed_reliable": False, "next_page": False,
            }
    return result


def _is_txid(value):
    return isinstance(value, str) and bool(_TXID_TEXT.fullmatch(value))


def _whole_above_zero(value):
    """A whole number above 0, whether the JSON wrote it as 5 or 5.0."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    return isinstance(value, float) and value.is_integer() and value > 0


def _read_half(half, confirmed):
    """What one half (confirmed or unconfirmed) of a bulk history entry says.

    `"listed"`, `"empty"` or `"unclear"`. One transaction listed is history, whatever the error
    says ("truncated" keeps a list); a confirmed one needs a block height above 0. An empty half
    is empty only without an error, or with the error "Not Found".
    """
    if not isinstance(half, dict):
        return "unclear"
    result = half.get("result")
    error = half.get("error")
    items = result if isinstance(result, list) else []
    for item in items:
        if isinstance(item, dict) and _is_txid(item.get("tx_hash")) and (
                not confirmed or _whole_above_zero(item.get("height"))):
            return "listed"
    if items:
        return "unclear"
    if isinstance(result, list) and (error is None or error == ""):
        return "empty"
    if result is not None and not isinstance(result, list):
        return "unclear"
    if isinstance(error, str) and _NOT_FOUND.fullmatch(error.strip()):
        return "empty"
    return "unclear"


def history_verdict(entry, unreliable):
    """Whether one bulk history entry shows the address used.

    True when either half lists a transaction, False when both halves are complete and empty
    and the unconfirmed half can be vouched for, None when the answer proves neither.
    """
    confirmed = _read_half(entry.get("confirmed"), True)
    unconfirmed = _read_half(entry.get("unconfirmed"), False)
    if confirmed == "listed" or unconfirmed == "listed":
        return True
    if confirmed == "empty" and unconfirmed == "empty" and not unreliable:
        return False
    return None


def _bulk_used(client, path, addresses):
    """`{address: bool}` for the addresses a bulk history answer decides (see `history_verdict`).

    An address the answer does not decide, does not list or lists twice is left out.
    """
    addresses = [check_address(a) for a in addresses]
    if not addresses or len(addresses) > MAX_ADDRESSES:
        raise CoreError("Ask for 1 to 20 addresses at a time.", "bad address count")
    _, headers, body = client._post_json(path, {"addresses": addresses})
    data = parse_json(body)
    if not isinstance(data, list):
        raise ParseError("The history answer is not a list.", "not_list")
    lowered = dict((str(k).lower(), v) for k, v in (headers or {}).items())
    unreliable = str(lowered.get(UNRELIABLE_HEADER, "")).strip().lower() == "false"
    answers, seen = {}, set()
    for entry in data:
        address = entry.get("address") if isinstance(entry, dict) else None
        if not isinstance(address, str) or address not in addresses:
            continue
        if address in seen:
            answers.pop(address, None)
            continue
        seen.add(address)
        used = history_verdict(entry, unreliable)
        if used is not None:
            answers[address] = used
    return answers


def bitails_history_verdict(body, address):
    """Whether a Bitails history answer lists a transaction for `address`.

    True when it lists one, False when its list is empty, None when the answer is not
    understood. The answer is a list with one `{address, scripthash, histories}` entry.
    """
    record = body
    if isinstance(body, list):
        if not body:
            return False
        record = next((item for item in body
                       if isinstance(item, dict) and item.get("address") == address), None)
        if record is None and len(body) == 1 and (
                not isinstance(body[0], dict) or "address" not in body[0]):
            record = body[0]
    if not isinstance(record, dict):
        return None
    # An answer about another address is not understood.
    if "address" in record and record["address"] != address:
        return None
    histories = record.get("histories")
    if not isinstance(histories, list):
        return None
    if not histories:
        return False
    if any(isinstance(item, dict) and _is_txid(item.get("txid")) for item in histories):
        return True
    return None


class WhatsOnChain(_Client):
    """BSV Association read service (family `bsva`). `base_url` ends with /bsv/main or /bsv/test."""

    api_key_header = "Authorization"

    def chain_info(self):
        return _chain_info(self._get_json("/chain/info")[2])

    def address_history(self, addresses):
        """Bulk history of 1 to 20 addresses: `{address: {...}}` (see `_bulk_history`)."""
        return _bulk_history(self, "/addresses/history/all", addresses)

    def address_used(self, addresses):
        """Whether 1 to 20 addresses have history: `{address: bool}` (see `_bulk_used`)."""
        return _bulk_used(self, "/addresses/history/all", addresses)

    def raw_tx(self, txid):
        return self._raw_tx("/tx/%s/hex" % check_txid(txid))

    def tsc_proof(self, txid):
        """The TSC proof as parsed JSON, or None when there is none (404)."""
        status, _, data = self._get_json("/tx/%s/proof/tsc" % check_txid(txid), accept=(200, 404))
        return None if status == 404 else self._unwrap_proof(data)


class BananaBlocks(_Client):
    """BananaBlocks read service (its own family). `base_url` is `https://bananablocks.com/api/v1`."""

    api_key_header = "X-API-Key"
    MIRROR = "/bsv/main"

    def chain_info(self):
        return _chain_info(self._get_json(self.MIRROR + "/chain/info")[2])

    def headers(self, from_height, to_height):
        """Raw 80-byte headers of a height range (at most 2,016) as a list of bytes."""
        from_height, to_height = _int(from_height, "height"), _int(to_height, "height")
        if to_height < from_height or to_height - from_height + 1 > 2016:
            raise CoreError("Ask for 1 to 2,016 headers at a time.", "bad range")
        _, _, body = self._call("GET", "/block/headers/%d-%d" % (from_height, to_height),
                                max_bytes=HEADER_RANGE_MAX_BYTES)
        if not body or len(body) % 80 or len(body) // 80 > to_height - from_height + 1:
            raise ParseError("The header answer is not whole 80-byte headers.", "bad length")
        return [bytes(body[i:i + 80]) for i in range(0, len(body), 80)]

    def address_history(self, addresses):
        """Bulk history. The unconfirmed part is flagged unreliable when the answer says so."""
        return _bulk_history(self, self.MIRROR + "/addresses/history/all", addresses,
                             UNRELIABLE_HEADER)

    def address_used(self, addresses):
        """Whether 1 to 20 addresses have history: `{address: bool}` (see `_bulk_used`)."""
        return _bulk_used(self, self.MIRROR + "/addresses/history/all", addresses)

    def raw_tx(self, txid):
        return self._raw_tx("/tx/%s/hex" % check_txid(txid))

    def tsc_proof(self, txid):
        """TSC proof with the Merkle root as target, or None (404, not confirmed yet)."""
        status, _, data = self._get_json("/tx/%s/proof" % check_txid(txid), accept=(200, 404))
        return None if status == 404 else self._unwrap_proof(data)

    def exchange_rate(self, currency):
        code = check_code(currency).lower()
        if code not in rates.BANANABLOCKS_CURRENCIES:
            return None
        _, _, body = self._call("GET", "/exchangerate?currency=%s" % code)
        return rates.parse_bananablocks(body, code)


class Bitails(_Client):
    """Bitails read service (family `bitails`). `base_url` is the main or the test API host."""

    api_key_header = "apikey"

    def tip(self):
        data = self._get_json("/block/latest")[2]
        if not isinstance(data, dict):
            raise ParseError("The answer is not an object.", "not_object")
        block_hash = data.get("hash")
        if not (isinstance(block_hash, str) and len(block_hash) == 64 and is_hex(block_hash)):
            raise ParseError("The answer has a bad block hash.", "bad_field")
        return {"height": _int(data.get("height"), "height"), "hash": block_hash.lower()}

    @staticmethod
    def _header(data):
        text = data.get("header") if isinstance(data, dict) else None
        if not (isinstance(text, str) and len(text) == 160 and is_hex(text)):
            raise ParseError("The answer has no 80-byte header.", "bad_field")
        return bytes.fromhex(text)

    def header_by_height(self, height):
        height = _int(height, "height")
        return self._header(self._get_json("/block/header/height/%d/raw" % height)[2])

    def header_by_hash(self, block_hash):
        return self._header(self._get_json("/block/%s/header" % check_txid(block_hash))[2])

    def address_history(self, address, pgkey=None):
        """Confirmed history of one address: `{"confirmed": [{txid, height}], "pgkey": str|None}`."""
        path = "/address/%s/history" % check_address(address)
        if pgkey:
            if not re.match(r"^[A-Za-z0-9_=-]{1,200}$", str(pgkey)):
                raise CoreError("Bad page key.", "bad pgkey")
            path += "?pgkey=%s" % pgkey
        data = self._get_json(path)[2]
        entries, key = [], None
        if isinstance(data, dict):
            key = data.get("pgkey")
            if "histories" not in data and "history" not in data:
                raise ParseError("The history answer is malformed.", "bad_field")
            data = data.get("histories", data.get("history"))
        if not isinstance(data, list):
            raise ParseError("The history answer is malformed.", "bad_field")
        for item in data:
            if isinstance(item, dict) and "histories" in item:
                key = item.get("pgkey", key)
                group = item["histories"]
            else:
                group = [item]
            for entry in group:
                if not isinstance(entry, dict):
                    raise ParseError("The history answer is malformed.", "bad_field")
                height = entry.get("blockheight")
                if height is None or height == 0:
                    continue
                entries.append({"txid": check_txid_parse(entry.get("txid")),
                                "height": _int(height, "height")})
        return {"confirmed": entries, "pgkey": key or None}

    def address_used(self, address):
        """Whether Bitails lists any transaction for the address, confirmed or not.

        True, False, or None when the answer is not understood. A 404 is read as an address
        Bitails never saw.
        """
        status, _, data = self._get_json(
            "/address/%s/history?limit=1" % check_address(address), accept=(200, 404))
        if status == 404:
            return False
        return bitails_history_verdict(data, address)

    def tx_status(self, txid):
        """`{"status": "confirmed" | "mempool" | "not_found", "block_height", "block_hash"}`."""
        status, _, data = self._get_json("/tx/%s/status" % check_txid(txid), accept=(200, 404))
        if status == 404:
            return {"status": "not_found", "block_height": None, "block_hash": None}
        if not isinstance(data, dict):
            raise ParseError("The answer is not an object.", "not_object")
        text = str(data.get("status", "")).strip().lower().replace(" ", "_")
        if text not in ("confirmed", "mempool", "not_found"):
            raise ParseError("The status is not known.", "bad_field")
        height, block_hash = None, None
        if text == "confirmed":
            height = _int(data.get("blockheight"), "height")
            if data.get("blockhash") is not None:
                block_hash = check_txid_parse(data.get("blockhash"))
        return {"status": text, "block_height": height, "block_hash": block_hash}

    def tsc_proof(self, txid):
        status, _, data = self._get_json("/tx/%s/proof/tsc" % check_txid(txid), accept=(200, 404))
        return None if status == 404 else self._unwrap_proof(data)

    def raw_tx(self, txid):
        return self._raw_tx("/download/tx/%s/hex" % check_txid(txid))


class CoinGecko(_Client):
    """CoinGecko price service. `base_url` is `https://api.coingecko.com/api/v3`."""

    api_key_header = "x-cg-demo-api-key"

    def exchange_rate(self, currency):
        code = check_code(currency).lower()
        _, _, body = self._call(
            "GET", "/simple/price?ids=%s&vs_currencies=%s&precision=full"
            % (rates.COINGECKO_ID, code))
        return rates.parse_coingecko(body, code)
