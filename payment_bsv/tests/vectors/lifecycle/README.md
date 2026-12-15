# Lifecycle vectors

`cases.json` holds status machine cases for every BSV payment plugin. A test harness replays each case's events in order, keeps the state below, rebuilds the snapshot after every event, calls `evaluate(snapshot, now)` with `now` = the event's `at`, applies the result, and checks the expectations.

A case `note` records a reading when a rule's words leave the case open (see "Readings" at the end).

## Conventions

- Times: ISO 8601 UTC strings, `YYYY-MM-DDTHH:MM:SSZ`. Comparisons are on the instant.
- Satoshis and heights: JSON integers. Fiat amounts, rates and tolerance: decimal strings.
- Txids: 64 lowercase hex characters. An output is named `"<txid>:<vout>"`.
- Families (operators of the read services): `bsva`, `bananablocks`, `bitails`. Any two different family codes are two families.
- `status`: `new`, `processing`, `settled`, `expired`, `invalid`.
- `exception`: `none`, `paid_partial`, `paid_over`, `paid_late`, `marked`.
- `held`: `none`, `pos_closed` (a point of sale order that is posted or invoiced, which Odoo refuses to pay into).
- `odoo_target`: `draft`, `pending`, `done`, `cancel`, `error`. Other platforms map them to their own states (Processing = pending, Settled = done).

## Case format

```
{"name": "...", "settings": {...}, "events": [{"at", "kind", "data"}], "expect": [...], "note": "..."}
```

`note` is present only on cases that rest on a reading.

### Settings

| Field | Meaning |
|---|---|
| `speed_policy` | `"0"` Is unconfirmed, `"1"`, `"2"`, `"6"` Has at least N confirmations |
| `test_mode` | test network: no double-spend check, every new output gets `double_spend_state` `skipped` |
| `fiat`, `rate`, `tolerance` | for reference only; the amounts follow `amounts/rounding.json` and `amounts/tolerance.json` |
| `expected_sats`, `threshold_sats` | amounts of the invoice |
| `invoice_expiration`, `monitoring_expiration` | minutes |
| `created_at` | hand-out time |
| `expires_at` | `created_at + invoice_expiration` |
| `monitoring_ends_at` | `expires_at + monitoring_expiration` |
| `issued_height` | agreed tip height at hand-out: the first `tip` and the first `expiry_height` |

### Expectations

| Field | Check |
|---|---|
| `after_event` | index into `events`, counting from 0; the result of the evaluation run right after that event |
| `status`, `exception`, `held`, `odoo_target`, `watching`, `delayed` | equal to the result |
| `settled_outputs` | when present, the result's `settled_outputs` holds exactly these outputs (any order); when absent, it is empty |

Evaluate runs after every event, also where no expectation is listed, because its result feeds the next snapshot.

## Harness state

Initial invoice state: `status` `new`, `exception` `none`, `held` `none`, `odoo_target` `draft`, `accepted_at` null, `settled_at` null, `pos_closed` false, no outputs, `tip` = `expiry_height` = `issued_height`.

Each output keeps the snapshot fields of "Output snapshot" below plus these harness fields: `first_mined` (its first listing gave a height), `block_height` (set by a checked proof), `gone_seen_at`.

`confirmations` = `tip - block_height + 1` when `block_height` is set and not above `tip`, else 0.

## Events

| `kind` | `data` | Effect on the state |
|---|---|---|
| `time` | `{}` | none: a check run that sees nothing new |
| `tip` | `{height}` | the agreed tip height becomes `height` |
| `output_listed` | `{txid, vout, sats, family, height?, final?, raw_ok?, coinbase?}` | one family lists the txid for the invoice address. First listing of `txid:vout`: create the output with `sats`, `first_listed_at = at`, `families = [family]`, `first_mined` = `height` present, `final` = `data.final` (default true; always true when `first_mined`), `raw_ok` = `data.raw_ok` (default true), `coinbase` = `data.coinbase` (default false), `double_spend_state` = `skipped` when `test_mode` or `first_mined`, else `pending`, `on_time` = `at <= expires_at` or (`first_mined` and `height <= expiry_height`), `counted`, `counted_at_settlement`, `gone` false. A later listing of an existing output reads only `txid`, `vout`, `family`: add the family, clear `gone_seen_at` and `gone` (see "Gone") |
| `finality` | `{txid, final}` | `final` of every output of the txid (finality recheck of an unconfirmed transaction) |
| `output_mined` | `{txid, height, proof_ok}` | a Merkle proof for the txid was fetched. `proof_ok` true: it folds to a stored header at `height` (never above `tip`): `block_height = height` for every output of the txid, clear `gone_seen_at` and `gone` (see "Gone"). `proof_ok` false: no change |
| `unmined` | `{txid}` | the block holding the txid left the best chain: `block_height` null |
| `double_spend` | `{txid, state}` | double-spend check verdict: `double_spend_state` = `pending`, `accepted`, `conflict`, `unavailable` or `too_large` |
| `gone_observed` | `{txid}` | in this run the gone condition holds (see "Gone"): the txid is in no block of the best chain and both mempool-aware families answered reliably without listing it, after a chain step with no new reorg. If `gone_seen_at` is null, set it to `at`; else if `at - gone_seen_at >= 10 minutes`, `gone = true` |
| `pos_closed` | `{}` | `pos_closed = true`: the point of sale order is posted or invoiced. Sent only while `odoo_target` is not `done`. Other orders and invoices have no such event: a settled payment is done whatever the state of the order |
| `merchant` | `{action}` | `mark_settled` or `mark_invalid`, applied as "Merchant buttons" says before evaluate runs |

## Harness steps per event

1. Apply the event (table above).
2. When `at < expires_at`: `expiry_height = tip` (every check before expiry rewrites it; a check at or after `expires_at` does not).
3. Counting: an output that is not `counted` becomes `counted` (and stays so for good) when `raw_ok`, at least two families listed it, it is not `gone`, its `double_spend_state` is not `conflict`, and either it has `block_height` set or (it is not `first_mined` and it is `final`). An output first seen already mined counts only with a checked proof. Without `block_height` the two families must be the mempool-aware ones: `bsva` and `bananablocks` on the main network, `bsva` and `bitails` in test mode. No case lists an unconfirmed output on the main network by `bsva` and `bitails` only, so a harness that applies the plain two-family rule gets the same results.
4. Build the snapshot ("Invoice snapshot" and "Output snapshot" below) and call `evaluate(snapshot, at)`.
5. Write the result's `status`, `exception`, `held`, `odoo_target` into the state. When the status becomes `settled` from another status, `settled_at = at`. Every output in `settled_outputs` gets `counted_at_settlement = true`.
6. Check the expectations that name this event.

## Invoice snapshot

| Snapshot field | Odoo field (`payment.bsv.invoice`) |
|---|---|
| `status`, `exception`, `held`, `odoo_target` | same names |
| `accepted_at`, `settled_at` | same names |
| `pos_closed` | `pos_closed` |
| `expires_at`, `monitoring_ends_at` | same names |
| `expected_sats`, `threshold_sats` | same names |
| `speed_policy` | `speed_policy` |
| `test_mode` | not `is_live` |

## Output snapshot

| Snapshot field | Odoo field (`payment.bsv.output`) |
|---|---|
| `txid`, `vout`, `sats` | same names |
| `first_listed_at`, `on_time` | same names |
| `families` (comma list) | every family that listed the txid for the address in any check (see Readings) |
| `raw_ok`, `final`, `coinbase`, `double_spend_state` | same names |
| `confirmations` | `confirmations` |
| `counted`, `counted_at_settlement`, `gone` | same names |

`counted_at_settlement`: the output was counted and not gone when the invoice became Settled (by evaluate or by Mark settled).

## Result

`evaluate(snapshot, now)` returns `status`, `exception`, `held`, `odoo_target`, `delayed`, `watching`, `next_check_at`, `settled_outputs`, `events`. The vectors check all but `next_check_at` and `events`.

## Evaluate (exact order)

Definitions:
- An output is dropped when it is `gone`, or its `double_spend_state` is `conflict` and it has no confirmation yet. A transaction in a block is never dropped for a conflict.
- `C` = outputs with `counted` that are not dropped; `E` = outputs with `counted`. `received` = sum of `sats` over `C`.
- Arrival order: sort by `first_listed_at`, then `txid`, then `vout`.
- `full_out` = the output of `C`, in arrival order, at which the running total of `C` first reaches `threshold_sats`; else none. `late` = `full_out` is not `on_time`.
- `waiting` = there is an output with `raw_ok`, `final`, `on_time`, not `counted`, not dropped, listed by one family only.
- `delayed` is false unless step 4 sets it.

Steps:
1. **Fixed decisions and Settled.** If `accepted_at` is set, or `status` is `invalid` or `settled`: keep `status`, `exception`, `held`, `odoo_target`. A settled payment never changes by itself: a transaction that disappears later, a conflict or more money changes nothing here (the received total follows `C`). Go to step 5.
2. **Processing.** If `full_out` exists and (`status` is `processing`, or `status` is `new` and `full_out` is not `late`). Only a New payment moves to Processing:
   - the outputs in `C` that meet the settle condition (see "Settle condition") add up to at least `threshold_sats` (an extra output that is still unconfirmed never holds it back): `status` `settled`; `exception` `paid_over` when `received > expected_sats`, else `none`; `held` = `pos_closed` when `pos_closed`, else `none`; `odoo_target` `done` when `held` is `none`, else `pending`; `settled_outputs` = every output in `C`.
   - else if `now >= monitoring_ends_at`: `status` `invalid`, `odoo_target` `error`. This is the only way to Invalid by itself: a payment that was fully paid and is still not settled at the end of monitoring.
   - else: `status` `processing`; `exception` `paid_over` when `received > expected_sats`, else `none`; `odoo_target` `pending`.
3. **Late.** If `full_out` exists and step 2 did not apply (`full_out` is `late`, or `status` is `expired`): `status` `expired`, `exception` `paid_late`, `odoo_target` `cancel`. An Expired payment that gets the full amount later stays Expired, Paid late, until the merchant clicks Mark settled.
4. **Not paid in full** (no `full_out`). A Processing payment that lost its transaction comes here too. `keep` = `odoo_target` when it is `pending`, else `draft` (the Odoo transaction is not touched on New):
   - `now < expires_at`: `status` `new`; `exception` `paid_partial` when `received > 0`, else `none`; `odoo_target` `keep`.
   - `now >= expires_at`, `waiting`, `now < monitoring_ends_at`, and `status` is `new`: stays `new` (`exception` as above), `odoo_target` `keep`, `delayed` true.
   - else: `status` `expired`; `exception` `paid_partial` when `received > 0`, else `none`; `odoo_target` `cancel`.
5. **Watching**, every status: `watching` = `now < monitoring_ends_at`, or `status` is `settled` and some output with `counted_at_settlement` and not `gone` has fewer than 6 confirmations (100 for a coinbase output).
6. `next_check_at`: `now + 60 s` for New, Processing, Expired; `now + 600 s` for Settled and Invalid while watched, and never later than the next of these moments still ahead of `now`: `expires_at - 60 s` and `expires_at` for New, `monitoring_ends_at` for every status (not in the vectors).
7. Paid over compares with `expected_sats`, never with the threshold: an exact rounding surplus is not Paid over because `expected_sats` is already rounded up.

## Settle condition

An output in `C` meets the settle condition when:
- `"1"`, `"2"`, `"6"`: `confirmations >= N`.
- `"0"` (Is unconfirmed): `confirmations >= 1`, or `final` with `double_spend_state` `accepted`, `unavailable` or `skipped`. When the double-spend check cannot run (`unavailable`, or `skipped` in test mode), no double spend is assumed. `pending` waits for 1 confirmation, and so does `too_large` (a payer transaction the check cannot read within the call budget of the chain data services).
- A coinbase output meets any setting only at 100 confirmations.

## Gone

An output is gone after two observations of the gone condition at least 10 minutes apart. A listing by any family or a proof that folds clears the observation and `gone`. A gone output leaves `C` but stays in `E`. Before settlement it is dropped from the received total, and the payment goes back to New (or on to Expired). A Settled payment stays Settled.

## Merchant buttons

| `action` | Allowed when | Effect before evaluate |
|---|---|---|
| `mark_settled` (Mark settled) | `status` is `new`, `processing`, `expired` or `invalid` | `status` `settled`, `exception` `marked`, `held` `none`, `accepted_at = at`, `settled_at = at`, `odoo_target` `done`; `counted_at_settlement` = true for every output in `C` and false for every other output |
| `mark_invalid` (Mark invalid) | `status` is `new`, `processing` or `expired`, or `settled` with `exception` `marked` | `status` `invalid`, `exception` `marked`, `held` `none`, `accepted_at = at`, `odoo_target` `error` |

Odoo's own "Mark as Confirmed" on a transaction gives the same result as `mark_settled`. A platform may refuse a button for its own reasons (for example a point of sale order that is already closed). The vectors use buttons only where they are allowed.

## Status table

Case names start with the row they cover.

| Row | Status + exception | Condition | `odoo_target` |
|---|---|---|---|
| 1 | New | before expiry, nothing counted | draft |
| 2 | New + Paid partial | before expiry, 0 < received < threshold | draft |
| 3 | Processing | received >= threshold, the deciding output on time, not yet settled | pending |
| 4 | Processing + Paid over | as 3 and received > expected | pending |
| 5 | Settled | settle condition met | done |
| 6 | Settled + Paid over | as 5 and received > expected | done (the Paid over message is the state message) |
| 7 | Settled, point of sale order posted or invoiced | as 5 and `pos_closed` | pending (held) |
| 8 | Settled, more money later | more money reaches a done payment | done; only the received total grows |
| 9 | Expired | expiry passed, nothing counted, no on-time output waiting for a second family | cancel |
| 10 | Expired + Paid partial | expiry passed, 0 < received < threshold | cancel |
| 11 | Expired + Paid late | the output that brought the total to the threshold was not on time, or the payment was already Expired when it reached the threshold | cancel until Mark settled |
| 12 | Invalid (monitoring) | fully paid, Processing at monitoring end | error |
| 13 | New again | a counted transaction before settlement is gone or in conflict and the rest is below the threshold | unchanged (pending after Processing) |
| 14 | Settled, transaction gone later | an output counted at settlement is gone | done, unchanged |
| 15 | any + Marked | merchant button | done or error |

## Not covered here

State messages and notes on the linked documents, `next_check_at`, read-level delays (a family that does not answer, a transaction over the size cap), the cap on counted outputs per invoice, refund transactions, Broadcaster replies (`broadcaster/replies.json`), header and proof checks (`headers/`, `proofs/`), and amounts (`amounts/`).

## Readings

The rules leave these points open. The vectors follow the reading given here.

1. **Target in the snapshot.** Step 1 keeps the current target, and step 4 keeps it for New, which the outputs alone cannot give, so the snapshot carries `odoo_target` as an input.
2. **Families.** `waiting` needs "listed by one family only", which no stored output field records. The snapshot carries `families`: every family that listed the txid for the address in any check so far. Counting also uses this set: two families need not list the txid in the same check.
3. **Exception on Invalid.** Step 2 names no exception for Invalid. The exception is kept as it was (case "row 12 Processing + Paid over at monitoring end ...").
4. **Waiting after expiry.** Step 4 "stays New" applies only to an invoice that is still New. An Expired invoice whose only uncounted output is on time (first seen already mined at a height not above `expiry_height`) but listed by one family stays Expired, target `cancel`, `delayed` false, until a second family lists it (cases "first seen after expiry, already mined ..." and both "same arrival time ..." cases). Once a second family lists it and the total reaches the threshold, the payment stays Expired with Paid late, as step 3 says.
5. **Mark settled and `counted_at_settlement`.** Mark settled sets the flag to true for the outputs in `C` and to false for every other output, as "Output snapshot" defines it at the moment the invoice became Settled. The flag decides which outputs are watched for confirmations.
6. **`delayed`.** Evaluate sets `delayed` only in step 4. The check procedure also sets it when a read gets an answer from one family only or a transaction is too large to check; that part is outside these vectors.
7. **One of steps 2 to 4.** Step 1 says "go to step 5"; steps 2 to 4 do not. They are read as alternatives: the first of steps 2, 3 and 4 whose condition holds decides the result, then step 5 runs.
