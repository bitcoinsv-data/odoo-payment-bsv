# BSV payment test vectors

Shared test data for every BSV payment plugin. Each plugin runs the same files against its own code, so keys, addresses, amounts, chain checks and invoice statuses come out the same on every platform. A plugin repository keeps a byte copy of this folder and checks it against `SHA256SUMS`.

## Files

| File | Cases | What it checks |
|---|---|---|
| `keys/bip32.json` | 46 | extended public keys: BIP32 public child steps, receive keys 0/0 to 0/19, invalid and private keys |
| `addresses/p2pkh.json` | 23 | public key to P2PKH address and locking script on main and test; invalid addresses |
| `bip21/uris.json` | 12 | payment URI and amount text |
| `tx/parse.json` | 25 | raw transaction parsing, txid, coinbase test, size cap |
| `tx/ef.json` | 17 | Extended Format (BRC-30) built from a transaction and its parents |
| `finality/cases.json` | 24 | lock time and sequence finality |
| `broadcaster/replies.json` | 44 | Broadcaster replies to a double-spend check |
| `headers/chain.json` | 39 | block header checks, floors, chain work and reorgs |
| `proofs/tsc.json` | 42 | TSC Merkle proofs |
| `amounts/rounding.json` | 20 | fiat price to satoshis |
| `amounts/tolerance.json` | 80 | payment tolerance and payment outcome |
| `lifecycle/cases.json` | 45 | invoice status machine; rules and event vocabulary in `lifecycle/README.md` |

## Conventions

- Every JSON file is `{"version": 1, "source": "...", "cases": [...]}`. Some files add a `notes` list beside `cases` that explains the case fields. Loaders ignore keys they do not know.
- `name` is unique within a file. Other optional case keys (`note`, `source`, `kind`) are for reference.
- Satoshis, heights, indexes, lock times and sequences are JSON integers. Fiat amounts, rates and tolerances are decimal strings; read them with a decimal type, never a binary float. Chain work values are decimal strings because they are larger than 2^53.
- Hex is lowercase. Txids and block hashes are in display order (byte-reversed double SHA-256).
- Times are ISO 8601 UTC strings, `YYYY-MM-DDTHH:MM:SSZ`.
- Files are UTF-8 (in fact ASCII) with LF line ends and a final line end.
- `valid: false` cases name the exception class in `error`. Where two classes are both acceptable, `error_any_of` lists them instead. `reason` names the rule that failed; a test may compare it or ignore it. In `addresses/p2pkh.json` the reason is informative only: an empty string is `bad length` there and `bad checksum` in `keys/bip32.json`, depending on which check a decoder runs first.
- Generators: a case may hold a short recipe instead of a large value. The only one is `generate` with `kind` `repeat_output` in `tx/parse.json` (see below). A test expands it and checks `expected_size` and `expected_sha256` before using it.
- Check modes in `headers/chain.json`: `full`, `floor_only`, `work_only` (see below).
- The invoice events (`time`, `tip`, `output_listed`, `finality`, `output_mined`, `unmined`, `double_spend`, `gone_observed`, `pos_closed`, `merchant`) are defined in `lifecycle/README.md`.

### Sources

Each `source` string names where the values come from: a public specification, documentation page or source file with its address, or how the value was computed. The documents used are:

| Document | Address |
|---|---|
| BIP 32 | https://github.com/bitcoin/bips/blob/master/bip-0032.mediawiki |
| BIP 21 | https://github.com/bitcoin/bips/blob/master/bip-0021.mediawiki |
| Bitcoin Wiki, Technical background of version 1 Bitcoin addresses | https://en.bitcoin.it/wiki/Technical_background_of_version_1_Bitcoin_addresses |
| BSV Hub, Bitcoin address | https://hub.bsvblockchain.org/wiki/addresses-and-wallets/bitcoin-address |
| BSV Hub, Pay to public key hash | https://hub.bsvblockchain.org/higher-learning/bsv-academy/introduction-to-bitcoin-script/chapter-4-simple-scripts/03-pay-to-public-key-hash-p2pkh |
| Teranode `util/lock_time.go` | https://github.com/bsv-blockchain/teranode/blob/main/util/lock_time.go |
| BSV node `src/pow.cpp` | https://github.com/bitcoin-sv/bitcoin-sv/blob/master/src/pow.cpp |
| BananaBlocks API and Bitails API (live answers of 2026-12-06) | https://bananablocks.com/api/v1/ and https://api.bitails.io/ |
| Bitails API documentation | https://docs.bitails.io/ |
| BSV Broadcaster documentation | https://docs.bsvblockchain.org/broadcasting/bsv-broadcaster |
| BSV Broadcaster README | https://github.com/bsv-blockchain/broadcaster/blob/main/README.md |
| TSC Merkle proof standard | https://tsc.bsvblockchain.org/standards/merkle-proof-standardised-format/ |
| BRC-30 Extended Format | https://github.com/bitcoin-sv/BRCs/blob/master/transactions/0030.md |
| Electrum protocol methods | https://github.com/spesmilo/electrum-protocol/blob/master/docs/protocol-methods.rst |
| BSV Python SDK | https://github.com/bsv-blockchain/py-sdk |
| Bitcoin Core test framework (MIT), used only to compute values | https://github.com/bitcoin/bitcoin/tree/master/test/functional/test_framework/crypto |

Values were computed by two separate implementations (for keys, addresses and Extended Format one of them is the BSV Python SDK) and the results agreed on every case.

## Case schemas and rules

### `keys/bip32.json`

`{name, kind, extended_key, network, depth, valid, error?, reason?, derivations: [{path, pubkey_hex, address, child_extended_key?}], spec_lines?, key_origin?, source_line?, why?}`

`spec_lines` and `source_line` are line numbers in the published bip-0032.mediawiki (test vector 5: lines 293 to 308).

- `kind` `ckd_step`: one public child step of a BIP32 test vector. `extended_key` is the parent; the single derivation gives the child public key, its address and `child_extended_key`. `spec_lines` are the BIP 32 lines of parent and child.
- `kind` `wallet_key`: a key the plugin accepts (any depth). `derivations` are the receive keys `0/0` to `0/19` (child 0, then child i, both non-hardened). The tpub cases are BIP32 test vector keys with the testnet version bytes `043587CF`; they belong to no wallet.
- `kind` `invalid`: the plugin refuses the key. `error` is `PrivateKeyRefused` or `BadKey`. The 16 cases of BIP32 test vector 5 carry `source_line` (their line in BIP 32) and `why` (the text in brackets on that line).
- `network` is `main` or `test` from the version bytes (null when unknown or unreadable). `depth` is byte 4 (null when the length is not 78 bytes).
- Check order, the first rule that fails decides: text starting `xprv` or `tprv`; Base58Check alphabet and checksum; length 78; version bytes (private `0488ADE4`/`04358394`, public `0488B21E`/`043587CF`); public key prefix `02`/`03` and a point on the curve; at depth 0 a zero parent fingerprint and child number. The `notes` of the file give the full list.

### `addresses/p2pkh.json`

Valid: `{name, pubkey_hex, network, address, hash160_hex, script_hex, valid: true}`. `script_hex` is `76a914{hash160_hex}88ac`; the version byte is `00` on main and `6f` on test. Invalid: `{name, address, network, valid: false, reason}` with reason `wrong version`, `bad checksum`, `bad length` or `bad character`, checked against `network`.

### `bip21/uris.json`

`{name, address, sats, uri, address_only}`. `uri` = `bitcoin:{address}?sv&amount={sats // 100000000}.{sats % 100000000 with 8 digits}`, written with integer arithmetic. `address_only` is the bare address.

### `tx/parse.json`

Valid: `{name, raw_hex, txid, version, inputs: [{prev_txid, vout, script_sig_hex, sequence}], outputs: [{satoshis, script_hex}], locktime, is_coinbase, valid: true, source?}`. Invalid: `{name, raw_hex, txid: null, valid: false, error, reason}` with `error` `ParseError` (`no data`, `not hex`, `truncated`, `trailing bytes`) or `TooLarge` (more than 1,000,000 bytes).

- `txid` = double SHA-256 of the raw bytes, reversed, hex. A coinbase transaction has one input whose outpoint is 32 zero bytes with index `0xFFFFFFFF`.
- `generate` `{kind: "repeat_output", version, locktime, inputs, output: {satoshis, script_hex}, count}` expands to: version (4 bytes LE), varint(number of inputs), each input (txid reversed, vout 4 bytes LE, varint(script length), script, sequence 4 bytes LE), varint(count), `count` times the output (satoshis 8 bytes LE, varint(script length), script), lock time (4 bytes LE). Generated cases have no `raw_hex`; the valid one uses `outputs_repeat` instead of `outputs`. The two generated cases are exactly 1,000,000 bytes (accepted) and 1,000,001 bytes (`TooLarge`).

### `tx/ef.json`

`{name, raw_hex, parents: [{txid, raw_hex}], ef_hex, valid, error?, reason?}`. `ef_hex` = version (4 bytes LE), `0000000000ef`, varint(inputs), per input the outpoint, script and sequence followed by the spent output's satoshis (8 bytes LE) and locking script, then the outputs and lock time (BRC-30). A parent is used only when its double SHA-256 equals the input's outpoint txid, whatever `txid` it is listed under. Rejected cases have `ef_hex` null and `error` `CoreError` (`parent hash mismatch`, `parent missing`, `parent output missing`; `CoreError` means the base class or any subclass) or `TooLarge` (more than 50 inputs).

### `finality/cases.json`

`{name, locktime, sequences, next_height, mtp, final}`. `final` is true when every sequence is `4294967295`, or `locktime` is 0, or (`locktime < 500000000` and `locktime < next_height`), or (`locktime >= 500000000` and `locktime < mtp`). Comparisons are strict. Some boundary cases use an `mtp` below 500,000,000 as a test input only.

### `broadcaster/replies.json`

`{name, method, http_status, headers, body, double_spend_submits_before, prior_460_count, expected_double_spend_state, expected_resubmit, expected_reread_policy, expected_module_error, expected_competing_txs, expected_double_spend_submits_after, source}`. Only `status`, `txStatus`, `competingTxs` and the start of `extraInfo` in `body` drive the result; other body text is illustrative. Txids are made up.

- `POST` adds 1 to the submit count (`expected_double_spend_submits_after` = `double_spend_submits_before + 1`); `GET` does not.
- `POST` 202 and `GET` 200: map `txStatus` (below); no resubmit.
- `POST` 400 with body `status` 460: the first time (`prior_460_count` 0) state `pending`, reread the policy and resubmit; the second time `unavailable` and a module error.
- `POST` 400 with 476: `pending`; resubmit while the submit count after this POST is below 3.
- `POST` 400 with any other code: `conflict` (a network rejection).
- `POST` 503: `pending`; resubmit while the submit count after this POST is below 3. A `Retry-After` header is honoured for timing and does not change the state.
- `GET` 404: resubmit to the same instance while `double_spend_submits_before` is below 2 (state `pending`); then `unavailable`.
- `txStatus` mapping: missing = `pending`; `SEEN_ON_NETWORK`, `SEEN_MULTIPLE_NODES`, `MINED`, `IMMUTABLE` = `accepted`; `DOUBLE_SPEND_ATTEMPTED` = `conflict`; `REJECTED` with `extraInfo` starting `no network verdict` = `unavailable`; any other `REJECTED` = `conflict` (a network rejection, whatever its code); `RECEIVED`, `SENT_TO_NETWORK`, `ACCEPTED_BY_NETWORK`, `PENDING_RETRY`, `STUMP_PROCESSING`, `UNKNOWN` = `pending`.
- `expected_competing_txs` is the body's `competingTxs` on a conflict when present, else null.

### `headers/chain.json`

`{name, network, check, headers_hex: [...], expect, note}`; `work_only` cases add `first_height`, `branch_hex`, `stored_work`, `branch_work`. `expect` is `{valid: true}` or `{valid: false, error: "HeaderError", reason}`.

Rules, in order, for each 80-byte header of the list:
1. Compact target range (both networks): the target from `bits` is not negative, not zero, does not overflow and is not above the target of `0x1d00ffff`. Reason `bad_bits`. This runs before proof of work.
2. Proof of work (`check` `full` only): the block hash as a number is at most the target. Reason `pow`.
3. Linkage: from the second header on, the previous-hash field equals the hash of the header before it. Reason `link`.
4. Main network only, absolute floor: target at most 256 x the target of `0x1816db02` (that is the target of `0x1916db02`). Reason `absolute_floor`.
5. Main network only, relative floor, from the 145th header of the list on: target at most 4 x the median target of the 144 headers below it. Reason `relative_floor`. The vectors use windows whose two middle values are equal, so no median rounding rule is needed.

On the test network the floors are off. `floor_only` cases are crafted headers without real proof of work: skip rule 2 and apply the others. `work_only` cases test a reorg: `headers_hex[0]` is the fork header at `first_height`, `headers_hex[1:]` the stored branch above it, `branch_hex` the new branch. Chain work of a header = floor(2^256 / (target + 1)); `stored_work` and `branch_work` are the sums. The new branch is accepted only with strictly more work; `expect` gives `accepted`, `tip_height`, `tip_hash`, and on refusal reason `not_more_work`. Proof of work is not checked in these cases.

### `proofs/tsc.json`

`{name, txid, proof, header_hex, valid, index?, error?, error_any_of?, reason?, note, source?}`. `proof` is a JSON object, or a string holding the raw answer text that must first be parsed as JSON. `valid: true` cases give the proof `index`.

Checks in order:
1. Parse: `not_json`, `not_object`, `missing_field` (`index`, `txOrId`, `target`, `nodes`), `bad_index` (not a non-negative integer), `bad_nodes` (not a list): `ParseError`.
2. More than 64 nodes (`too_many_nodes`), a node that is neither `*` nor 64 hex characters (`bad_node`), `txOrId` not equal to `txid` or not hex (`txid_mismatch`): `ParseError` or `ProofError` (`error_any_of`).
3. Fold: start from `txOrId` reversed to internal byte order. For each node (reversed; `*` means a copy of the current hash): when the index is odd, a `*` or a node equal to the current hash is refused (`duplicate_at_odd_index`), else current = sha256d(node + current); when the index is even, current = sha256d(current + node). Halve the index after each node. The index must be 0 after the last node (`index_not_zero`).
4. The folded root, reversed, must equal the Merkle root of `header_hex`. With `targetType` `merkleRoot` the `target` must equal that root; without `targetType` the `target` is a block hash and must equal the hash of `header_hex`. Failures: `root_mismatch`. Errors from steps 3 and 4 are `ProofError`.

### `amounts/rounding.json` and `amounts/tolerance.json`

`{name, fiat, rate, expected_sats}` and `{name, fiat, rate, tolerance, expected_sats, threshold_sats, received_sats, outcome}`. `rate` is fiat units per 1 BSV; `tolerance` is a percent from 0 to 100.

- `expected_sats` = max(1, ceil(fiat x 100000000 / rate)).
- `threshold_sats` = max(1, ceil(fiat x (100 - tolerance) / 100 x 100000000 / rate)).
- `outcome`: `unpaid` when `received_sats` is 0; `paid_over` when `received_sats > expected_sats`; `paid_partial` when `received_sats < threshold_sats`; `paid` otherwise. Paid over compares with `expected_sats`, never with the threshold.
- Compute with exact decimal or rational arithmetic. Two cases of `amounts/rounding.json` show where binary floating point gives 1 satoshi more.

### `lifecycle/cases.json`

`{name, settings, events: [{at, kind, data}], expect: [{after_event, status, exception, held, odoo_target, watching, delayed, settled_outputs?}], note?}`. The harness, the event vocabulary, the evaluate steps and the readings are in `lifecycle/README.md`.

## Checksums

`SHA256SUMS` holds the SHA-256 of every other file in this folder, with paths relative to it. Check a copy with `sha256sum -c SHA256SUMS`.

## Licence

This folder is released under CC0-1.0 (CC0 1.0 Universal, see `LICENSE`), so every plugin can use it whatever its own licence. Values taken from BIP 32 keep the BIP 32 notice below.

## BIP 32 notice

`keys/bip32.json` holds extended keys copied from BIP 32 test vectors 1, 2 and 5 (https://github.com/bitcoin/bips/blob/master/bip-0032.mediawiki). Public keys and addresses in `keys/bip32.json`, `addresses/p2pkh.json` and `bip21/uris.json` are derived from those keys. BIP 32 states: "This BIP is licensed under the 2-clause BSD license."

Copyright (c) the BIP 32 authors

Redistribution and use in source and binary forms, with or without modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the following disclaimer in the documentation and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

## Other third-party data

- Real transactions in `tx/parse.json` and `tx/ef.json` are public chain data, taken from the Electrum protocol documentation, a public document quoting block 1, and the BSV Python SDK test data; their txids are published with them.
- The live headers in `headers/chain.json` and the live proof in `proofs/tsc.json` are public chain data as answered by the BananaBlocks and Bitails APIs.
- Every other key, transaction, header and txid is made up for these vectors and belongs to no wallet.
