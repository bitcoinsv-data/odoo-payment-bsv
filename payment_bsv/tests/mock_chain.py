"""An in-memory chain that answers the outside services in the tests.

It plugs in as the core transport: `transport(method, url, headers, body, connect_timeout,
read_timeout, max_bytes)` returns `(status, headers, body)`. No test opens a connection.

What it holds, per network:
* a best chain of crafted blocks (real hashes and Merkle trees, no proof of work, so a test
  that wants the header rules to pass must skip the proof-of-work check),
* a mempool, and an address index over both,
* Broadcaster states per transaction,
* exchange rates per price source.

Failures are switched on per service with `fail(service, mode, only=None)`. The services are
`bsva` (WhatsOnChain), `bananablocks`, `bitails`, `arc_gp`, `arc_bsva_eu` and `coingecko`;
the modes are `timeout`, `429`, `503`, `500`, `404`, `413`, `garbage`, `truncated` and
`unreliable`; `only` limits the failure to URLs that contain that text.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from ..bsv_core import address as core_address
from ..bsv_core import tx as core_tx
from ..bsv_core.errors import ServiceError, TooLarge
from ..bsv_core.util import display_hash, internal_hash, sha256d, write_varint

START_HEIGHT = 900000
MAIN_BITS = 0x1816DB02
TEST_BITS = 0x1D00FFFF
BASE_TIME = 1700000000
SERVICES = ("bsva", "bananablocks", "bitails", "arc_gp", "arc_bsva_eu", "coingecko")


def _dsha(text):
    return display_hash(sha256d(text.encode("utf-8")))


class MockTx(object):
    """A crafted raw transaction."""

    def __init__(self, raw):
        self.raw = raw
        self.txid = core_tx.txid(raw)
        self.hex = raw.hex()

    scripts = None

    def outputs(self):
        if self.scripts is not None:
            return [SimpleNamespace(script=script, satoshis=sats) for script, sats in self.scripts]
        return core_tx.parse(self.raw).outputs


_counter = [0]


def make_tx(payments, seed=None, locktime=0, sequence=0xFFFFFFFF, parent=None):
    """A transaction with one fake input and the given outputs.

    `payments` is a list of `(address or script bytes, satoshis)`. `parent` is a `(txid, vout)`
    to spend; without it a made-up outpoint is used.
    """
    if seed is None:
        _counter[0] += 1
        seed = _counter[0]
    prev, vout = parent or (_dsha("parent-%s" % seed), 0)
    raw = (1).to_bytes(4, "little") + write_varint(1)
    raw += internal_hash(prev) + vout.to_bytes(4, "little")
    script_sig = b"\x01\x01"
    raw += write_varint(len(script_sig)) + script_sig + sequence.to_bytes(4, "little")
    raw += write_varint(len(payments))
    for target, sats in payments:
        script = target if isinstance(target, bytes) else core_address.script_for_address(target)
        raw += int(sats).to_bytes(8, "little") + write_varint(len(script)) + script
    raw += locktime.to_bytes(4, "little")
    tx = MockTx(raw)
    if len(raw) > core_tx.MAX_RAW_BYTES:
        tx.scripts = [
            (t if isinstance(t, bytes) else core_address.script_for_address(t), int(n))
            for t, n in payments]
    return tx


def make_coinbase(height, network):
    script_sig = height.to_bytes(4, "little") + network.encode("ascii")
    raw = (1).to_bytes(4, "little") + write_varint(1) + b"\x00" * 32 + b"\xff\xff\xff\xff"
    raw += write_varint(len(script_sig)) + script_sig + b"\xff\xff\xff\xff"
    raw += write_varint(1) + (5000000000).to_bytes(8, "little") + write_varint(1) + b"\x51"
    raw += (0).to_bytes(4, "little")
    return MockTx(raw)


def merkle_root_and_proof(txids, index):
    """Merkle root (display hex) and TSC nodes for `txids[index]`."""
    level = [internal_hash(t) for t in txids]
    position = index
    nodes = []
    while len(level) > 1:
        original = len(level)
        if original % 2:
            level.append(level[-1])
        sibling = position ^ 1
        nodes.append("*" if sibling >= original else display_hash(level[sibling]))
        level = [sha256d(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
        position //= 2
    return display_hash(level[0]), nodes


class Block(object):
    def __init__(self, height, prev_hash, txs, bits, time, nonce):
        self.height = height
        self.txs = list(txs)
        self.txids = [t.txid for t in self.txs]
        self.merkle_root = merkle_root_and_proof(self.txids, 0)[0]
        self.raw = (
            (0x20000000).to_bytes(4, "little") + internal_hash(prev_hash)
            + internal_hash(self.merkle_root) + time.to_bytes(4, "little")
            + bits.to_bytes(4, "little") + nonce.to_bytes(4, "little"))
        self.hash = display_hash(sha256d(self.raw))
        self.prev_hash = prev_hash
        self.bits = bits
        self.time = time


class Chain(object):
    """The best chain of one network, with its mempool."""

    def __init__(self, network, length=60, bits=None, start=START_HEIGHT, salt=0):
        self.network = network
        self.bits = bits or (MAIN_BITS if network == "main" else TEST_BITS)
        self.blocks = []
        self.mempool = []
        self.known = {}
        self.salt = salt
        self._address_cache = {}
        prev = _dsha("before-%s" % network)
        for i in range(length):
            block = self._block(start + i, prev, [], self.bits, BASE_TIME + 600 * i)
            self.blocks.append(block)
            prev = block.hash

    def _block(self, height, prev, txs, bits, time):
        coinbase = make_coinbase(height, self.network + str(self.salt))
        block = Block(height, prev, [coinbase] + list(txs), bits, time, height + self.salt)
        for tx in block.txs:
            self.known[tx.txid] = tx
        return block

    # -- reading ---------------------------------------------------------------------------

    @property
    def tip(self):
        return self.blocks[-1]

    def block_at(self, height):
        index = height - self.blocks[0].height
        return self.blocks[index] if 0 <= index < len(self.blocks) else None

    def block_by_hash(self, block_hash):
        return next((b for b in self.blocks if b.hash == block_hash), None)

    def block_of(self, txid):
        for block in self.blocks:
            if txid in block.txids:
                return block
        return None

    def raw_headers(self, lo, hi):
        return b"".join(self.block_at(h).raw for h in range(lo, hi + 1) if self.block_at(h))

    # -- changing --------------------------------------------------------------------------

    def add_to_mempool(self, tx):
        self.known[tx.txid] = tx
        if tx.txid not in self.mempool and not self.block_of(tx.txid):
            self.mempool.append(tx.txid)
        return tx

    def pay(self, address, sats, confirmed=False, **kwargs):
        """A new transaction paying `address`: in the mempool, or mined in a new block."""
        tx = make_tx([(address, sats)], **kwargs)
        self.add_to_mempool(tx)
        if confirmed:
            self.mine()
        return tx

    def mine(self, txs=None, bits=None, blocks=1):
        """Add blocks. The first takes `txs`, or else the whole mempool."""
        taken = [self.known[t] for t in self.mempool] if txs is None else list(txs)
        for tx in taken:
            self.known[tx.txid] = tx
        last = None
        for _ in range(blocks):
            tip = self.tip
            last = self._block(tip.height + 1, tip.hash, taken, bits or self.bits, tip.time + 600)
            self.blocks.append(last)
            self.mempool = [t for t in self.mempool if t not in [x.txid for x in taken]]
            taken = []
        return last

    def reorg(self, depth, blocks=None, bits=None, requeue=True):
        """Replace the last `depth` blocks by `blocks` new ones (default `depth`)."""
        removed = self.blocks[-depth:]
        del self.blocks[-depth:]
        if requeue:
            for block in removed:
                for tx in block.txs[1:]:
                    self.add_to_mempool(tx)
        self.salt += 1000
        for _ in range(blocks if blocks is not None else depth):
            tip = self.tip
            self.blocks.append(self._block(
                tip.height + 1, tip.hash, [], bits or self.bits, tip.time + 601))
        return removed

    # -- the address index -----------------------------------------------------------------

    def _addresses_of(self, tx):
        cached = self._address_cache.get(tx.txid)
        if cached is not None:
            return cached
        found = set()
        for output in tx.outputs():
            script = output.script
            if len(script) == 25 and script[:3] == b"\x76\xa9\x14" and script[23:] == b"\x88\xac":
                found.add(core_address.address_from_hash160(script[3:23], self.network))
        self._address_cache[tx.txid] = found
        return found

    def history(self, address):
        """`(confirmed [(txid, height)], unconfirmed [txid])` of an address."""
        confirmed = []
        for block in self.blocks:
            for tx in block.txs:
                if address in self._addresses_of(tx):
                    confirmed.append((tx.txid, block.height))
        unconfirmed = [t for t in self.mempool if address in self._addresses_of(self.known[t])]
        return confirmed, unconfirmed

    def proof(self, txid):
        """`(block, TSC fields)` for a mined transaction, or None."""
        block = self.block_of(txid)
        if not block:
            return None
        index = block.txids.index(txid)
        root, nodes = merkle_root_and_proof(block.txids, index)
        return block, {"index": index, "txOrId": txid, "nodes": nodes, "root": root}


class MockChain(object):
    """All services of the tests: chains, mempools, Broadcasters and rates."""

    def __init__(self, main_blocks=60, test_blocks=60, main_bits=None, test_bits=None, salt=0):
        self.chains = {
            "main": Chain("main", main_blocks, main_bits, salt=salt),
            "test": Chain("test", test_blocks, test_bits, salt=salt),
        }
        # service -> (height, hash): a tip that the service reports instead of the real one.
        self.tip_override = {}
        # address -> list of (txid, height or None): bare listings with no transaction behind.
        self.history = {}
        # addresses whose listing carries a page token (more than one page of history)
        self.pages = set()
        # Whether the Bitails address check lists mempool transactions. Its documentation shows
        # only transactions in blocks.
        self.bitails_lists_mempool = False
        self.failures = {}
        self.lag = {}
        self.proof_tamper = {}
        self.raw_tamper = set()
        self.calls = []
        self.requests = []
        self.rates = {
            "coingecko": {"eur": "50.00", "usd": "54.321", "gbp": "42.5"},
            "bananablocks": {"usd": "54.30", "eur": "50.10", "gbp": "42.4"},
        }
        # Broadcaster: txid -> txStatus (default SEEN_ON_NETWORK); a status that has no entry
        # in `arc_posted` for a GET answers 404.
        self.arc_status = {}
        self.arc_posted = {}
        self.arc_post_reply = {}
        self.arc_get_reply = {}
        self.arc_policy = {"policy": {"maxscriptsizepolicy": 500000, "maxtxsizepolicy": 10000000}}

    # -- helpers for tests -----------------------------------------------------------------

    @property
    def main(self):
        return self.chains["main"]

    @property
    def test(self):
        return self.chains["test"]

    def add_payment(self, address, txid, height=None):
        """List a transaction for an address without a transaction behind it."""
        self.history.setdefault(address, []).append((txid, height))

    def fail(self, service, mode, only=None):
        self.failures[service] = (mode, only)

    def heal(self, service=None):
        if service is None:
            self.failures.clear()
        else:
            self.failures.pop(service, None)

    def count(self, service, text=None):
        return len([c for c in self.calls if c[0] == service and (text is None or text in c[2])])

    # -- routing ---------------------------------------------------------------------------

    @staticmethod
    def _route(url):
        """`(service, network, path)` for a request URL."""
        if "whatsonchain.com" in url:
            network = "test" if "/bsv/test" in url else "main"
            return "bsva", network, url.split("/bsv/%s" % network, 1)[1]
        if "bananablocks.com" in url:
            path = url.split("/api/v1", 1)[1]
            return "bananablocks", "main", path[len("/bsv/main"):] if path.startswith("/bsv/main") else path
        if "bitails.io" in url:
            network = "test" if "test-api.bitails.io" in url else "main"
            return "bitails", network, url.split("bitails.io", 1)[1]
        if "arcade.gorillapool.io" in url:
            return "arc_gp", "main", url.split(".io", 1)[1]
        if "arcade-eu-1" in url:
            return "arc_bsva_eu", "main", url.split(".tech", 1)[1]
        if "coingecko.com" in url:
            return "coingecko", "main", url.split("/api/v3", 1)[1]
        raise AssertionError("The mock chain does not know this address: %s" % url)

    def transport(self, method, url, headers, body, connect_timeout, read_timeout, max_bytes):
        service, network, path = self._route(url)
        self.calls.append((service, method, url))
        self.requests.append({"service": service, "method": method, "url": url,
                              "headers": dict(headers or {}), "body": body})
        failure = self.failures.get(service)
        mode = failure[0] if failure and (failure[1] is None or failure[1] in url) else None
        if mode == "timeout":
            raise ServiceError(0, None)
        if mode == "429":
            return 429, {"retry-after": "60"}, b"rate limit exceeded"
        if mode == "503":
            return 503, {"retry-after": "5"}, b"busy"
        if mode in ("500", "404", "413"):
            return int(mode), {}, b"failure"
        if mode == "garbage":
            return 200, {}, b"not json"
        status, reply_headers, answer = self._answer(service, network, method, path, body, mode)
        if len(answer) > max_bytes:
            raise TooLarge("The answer is too large.", "too large")
        return status, reply_headers, answer

    def _lagged_tip(self, service, network):
        if service in self.tip_override:
            height, block_hash = self.tip_override[service]
            return type("Tip", (), {"height": height, "hash": block_hash, "time": 0})()
        chain = self.chains[network]
        lag = self.lag.get(service, 0)
        return chain.blocks[-1 - lag] if lag < len(chain.blocks) else chain.blocks[0]

    @staticmethod
    def _json(data, status=200, headers=None):
        return status, headers or {}, json.dumps(data).encode("utf-8")

    def _answer(self, service, network, method, path, body, mode):
        chain = self.chains[network]
        if service in ("arc_gp", "arc_bsva_eu"):
            return self._arc(service, method, path, body)
        if service == "coingecko":
            return self._coingecko(path)
        if path == "/chain/info" and method == "GET":
            tip = self._lagged_tip(service, network)
            return self._json({"chain": network, "blocks": tip.height,
                               "bestblockhash": tip.hash, "mediantime": tip.time})
        if path.startswith("/exchangerate"):
            return self._exchange_rate(service, path)
        if path.endswith("/addresses/history/all") and method == "POST":
            return self._bulk(service, network, mode, json.loads(body.decode("utf-8"))["addresses"])
        if path.startswith("/block/headers/") and service == "bananablocks":
            lo, hi = [int(x) for x in path.rsplit("/", 1)[1].split("-")]
            return 200, {}, chain.raw_headers(lo, hi)
        if path.startswith("/tx/") and path.endswith("/hex") or path.startswith("/download/tx/"):
            return self._raw(service, chain, path.split("/")[-2])
        if "/proof" in path and path.startswith("/tx/"):
            return self._proof(service, chain, path.split("/")[2])
        if service == "bitails":
            return self._bitails(service, network, chain, path)
        raise AssertionError("The mock chain does not answer %s %s %s" % (service, method, path))

    # -- address history -------------------------------------------------------------------

    def _bare(self, address):
        return self.history.get(address, [])

    def _bulk(self, service, network, mode, addresses):
        chain = self.chains[network]
        out = []
        for address in addresses:
            chained_confirmed, chained_unconfirmed = chain.history(address)
            confirmed = [{"tx_hash": t, "height": h} for t, h in chained_confirmed]
            confirmed += [{"tx_hash": t, "height": h} for t, h in self._bare(address) if h]
            unconfirmed = [{"tx_hash": t} for t in chained_unconfirmed]
            unconfirmed += [{"tx_hash": t} for t, h in self._bare(address) if not h]
            part = {"result": unconfirmed, "error": ""}
            if mode == "truncated":
                part["error"] = "truncated"
            confirmed_part = {"result": confirmed, "error": ""}
            if address in self.pages:
                confirmed_part["nextPageToken"] = "next"
            item = {"address": address, "confirmed": confirmed_part,
                    "unconfirmed": part, "error": ""}
            out.append(item)
        headers = {"x-bb-unconfirmed-reliable": "false"} if mode == "unreliable" else {}
        return self._json(out, headers=headers)

    def _bitails(self, service, network, chain, path):
        if path == "/block/latest":
            tip = self._lagged_tip(service, network)
            return self._json({"hash": tip.hash, "height": tip.height})
        if path.startswith("/block/header/height/"):
            block = chain.block_at(int(path.split("/")[4]))
            if not block:
                return 404, {}, b"not found"
            return self._json({"header": block.raw.hex()})
        if path.startswith("/block/") and path.endswith("/header"):
            block = chain.block_by_hash(path.split("/")[2])
            if not block:
                return 404, {}, b"not found"
            return self._json({"header": block.raw.hex()})
        if path.startswith("/address/") and path.split("?")[0].endswith("/history"):
            address = path.split("/")[2]
            confirmed, unconfirmed = chain.history(address)
            entries = [{"txid": t, "blockheight": h} for t, h in confirmed]
            entries += [{"txid": t, "blockheight": h} for t, h in self._bare(address) if h]
            if path.endswith("?limit=1"):
                # The address check: the list shape of the Bitails documentation. Mempool
                # transactions (no block height) come first only when the switch is on.
                pending = []
                if self.bitails_lists_mempool:
                    pending = [{"txid": t} for t in unconfirmed]
                    pending += [{"txid": t} for t, h in self._bare(address) if not h]
                return self._json([{"address": address, "scripthash": "",
                                    "histories": (pending + entries)[:1]}])
            return self._json({"histories": entries, "pgkey": None})
        if path.startswith("/tx/") and path.endswith("/status"):
            txid = path.split("/")[2]
            block = chain.block_of(txid)
            if block:
                return self._json({"status": "confirmed", "blockheight": block.height,
                                   "blockhash": block.hash})
            if txid in chain.mempool:
                return self._json({"status": "mempool"})
            return 404, {}, b"not found"
        raise AssertionError("The mock chain does not answer Bitails %s" % path)

    # -- transactions and proofs -----------------------------------------------------------

    def _raw(self, service, chain, txid):
        tx = chain.known.get(txid)
        if not tx:
            return 404, {}, b"not found"
        if service in self.raw_tamper:
            other = make_tx([(b"\x51", 1)], seed="tamper")
            return 200, {}, other.hex.encode("ascii")
        return 200, {}, tx.hex.encode("ascii")

    def _proof(self, service, chain, txid):
        tamper = self.proof_tamper.get(service)
        found = chain.proof(txid)
        if not found:
            return 404, {}, b"Transaction not confirmed"
        block, fields = found
        if tamper == "garbage":
            return 200, {}, b'{"index": '
        proof = {"index": fields["index"], "txOrId": txid, "nodes": list(fields["nodes"])}
        if service == "bananablocks":
            proof.update({"targetType": "merkleRoot", "target": fields["root"]})
        elif service == "bsva":
            proof.update({"targetType": "hash", "target": block.hash})
        else:
            proof["target"] = block.hash
        if tamper == "node" and proof["nodes"]:
            proof["nodes"][0] = "00" * 32 if proof["nodes"][0] != "*" else "11" * 32
        elif tamper == "txid":
            proof["txOrId"] = "ee" * 32
        elif tamper == "header_kind":
            proof.update({"targetType": "header", "target": block.raw.hex()})
        elif tamper == "unknown_block":
            proof["target"] = "dd" * 32
        return self._json(proof)

    # -- rates -----------------------------------------------------------------------------

    def _exchange_rate(self, service, path):
        if service != "bananablocks":
            return 404, {}, b"not found"
        code = path.split("currency=")[1].lower() if "currency=" in path else "usd"
        value = self.rates["bananablocks"].get(code)
        if value is None:
            return 400, {}, b"unsupported currency"
        return 200, {}, ('{"currency": "%s", "rate": %s, "updated_at": 1}' % (code.upper(), value)).encode("ascii")

    def _coingecko(self, path):
        code = path.split("vs_currencies=")[1].split("&")[0]
        value = self.rates["coingecko"].get(code)
        if value is None:
            return 200, {}, b'{"bitcoin-cash-sv": {}}'
        return 200, {}, ('{"bitcoin-cash-sv": {"%s": %s}}' % (code, value)).encode("ascii")

    # -- Broadcasters ----------------------------------------------------------------------

    def _arc(self, service, method, path, body):
        if path == "/policy":
            return self._json(self.arc_policy)
        if method == "POST" and path == "/tx":
            ef_hex = body.decode("ascii")
            reply = self.arc_post_reply.get(service)
            if reply:
                return reply
            txid = self._txid_of_ef(ef_hex)
            self.arc_posted.setdefault(service, set()).add(txid)
            state = self.arc_status.get(txid, "SEEN_ON_NETWORK")
            return self._json({"txid": txid, "status": 202, "txStatus": state}, status=202)
        if method == "GET" and path.startswith("/tx/"):
            if self.arc_get_reply.get(service):
                return self.arc_get_reply[service]
            txid = path.split("/")[2]
            if txid not in self.arc_posted.get(service, ()):
                return 404, {}, b'{"status": 404}'
            return self._json({"txid": txid, "status": 200,
                               "txStatus": self.arc_status.get(txid, "SEEN_ON_NETWORK")})
        raise AssertionError("The mock chain does not answer %s %s %s" % (service, method, path))

    @staticmethod
    def _txid_of_ef(ef_hex):
        """The txid of the transaction inside an Extended Format hex."""
        raw = bytes.fromhex(ef_hex)
        marker = raw.index(b"\x00\x00\x00\x00\x00\xef")
        # Rebuild the plain transaction: drop the marker and each input's previous output.
        body = raw[:marker] + raw[marker + 6:]
        position = marker
        count = body[position]
        position += 1
        plain = body[:marker] + bytes([count])
        for _ in range(count):
            plain += body[position:position + 36]
            position += 36
            length = body[position]
            plain += body[position:position + 1 + length] + body[position + 1 + length:position + 5 + length]
            position += 5 + length
            position += 8
            script_length = body[position]
            position += 1 + script_length
        plain += body[position:]
        return core_tx.txid(plain)

    # -- installing ------------------------------------------------------------------------

    def install(self, testcase):
        """Make every outside call of the module go to this chain until the test ends."""
        patcher = patch(
            "odoo.addons.payment_bsv.models.payment_bsv_service.PaymentBsvService._transport",
            lambda service: self.transport,
        )
        patcher.start()
        testcase.addCleanup(patcher.stop)
        # The mock answers at once: no per-second wait, except in the tests of that wait.
        testcase.env["payment.bsv.service"].sudo().search([]).write({"budget_per_sec": 0})
        return self
