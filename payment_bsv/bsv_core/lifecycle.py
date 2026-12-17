"""Invoice status machine: `evaluate(snapshot, now)`.

Times are `datetime` objects; all of them must be naive or all aware. Output
names in `settled_outputs` are `"<txid>:<vout>"`.
"""

import collections
import datetime

COINBASE_MATURITY = 100
WATCH_CONFIRMATIONS = 6
CHECK_SECONDS_ACTIVE = 60
CHECK_SECONDS_WATCHED = 600
# A New payment is checked once more one minute before expiry.
EXPIRY_LEAD_SECONDS = 60

OutputSnapshot = collections.namedtuple(
    "OutputSnapshot",
    "txid vout sats first_listed_at on_time families raw_ok final coinbase double_spend_state "
    "confirmations counted counted_at_settlement gone")

InvoiceSnapshot = collections.namedtuple(
    "InvoiceSnapshot",
    "status exception held odoo_target accepted_at settled_at expires_at monitoring_ends_at "
    "expected_sats threshold_sats speed_policy pos_closed test_mode outputs unfetched",
    defaults=(False,))

Result = collections.namedtuple(
    "Result",
    "status exception held odoo_target delayed watching next_check_at settled_outputs events")


def output_name(output):
    return "%s:%s" % (output.txid, output.vout)


def expiry_checks(expires_at):
    """The moments the scheduled check looks at a New payment: one minute before expiry and at
    expiry."""
    return [expires_at - datetime.timedelta(seconds=EXPIRY_LEAD_SECONDS), expires_at]


def _dropped(output):
    """An output that no longer counts: its transaction vanished, or a conflict was reported.

    A conflict does not matter once the transaction is in a block.
    """
    return output.gone or (output.double_spend_state == "conflict" and output.confirmations < 1)


def _settle_condition(output, speed_policy):
    """Settle condition of one output: confirmations needed for the speed policy.

    When the double-spend check could not get an answer (`unavailable`, or `skipped`), no double spend is
    assumed. `too_large` (a transaction the check cannot read within the call budget) is
    not in this list: that output waits for 1 confirmation.
    """
    if output.coinbase:
        return output.confirmations >= COINBASE_MATURITY
    if str(speed_policy) == "0":
        return output.confirmations >= 1 or (
            output.final and output.double_spend_state in ("accepted", "unavailable", "skipped"))
    return output.confirmations >= int(speed_policy)


def evaluate(snapshot, now):
    """Run the status machine once and return a `Result`."""
    snap = snapshot
    outputs = list(snap.outputs)
    counted_set = [o for o in outputs if o.counted]                    # E
    counted = [o for o in counted_set if not _dropped(o)]              # C
    received = sum(o.sats for o in counted)
    expected = snap.expected_sats
    threshold = snap.threshold_sats
    ordered = sorted(counted, key=lambda o: (o.first_listed_at, o.txid, o.vout))
    full_out, running = None, 0
    for output in ordered:
        running += output.sats
        if running >= threshold:
            full_out = output
            break
    late = full_out is not None and not full_out.on_time
    waiting = any(o.raw_ok and o.final and o.on_time and not o.counted and not _dropped(o)
                  and len(set(o.families)) == 1 for o in outputs) or bool(snap.unfetched)

    status, exception, held, target = snap.status, snap.exception, snap.held, snap.odoo_target
    delayed = False
    settled_outputs = []

    if snap.accepted_at is not None or status in ("invalid", "settled"):
        # 1. Fixed decisions, and 2. Settled: a settled payment never changes by itself. More
        # money that reaches it only raises the received total.
        pass
    elif full_out is not None and (status == "processing" or (status == "new" and not late)):
        # 4. Processing. Only a New payment moves to Processing.
        # Settles once the outputs that meet the speed policy cover the amount (nothing is
        # still due). A later extra output never holds it back.
        confirmed = sum(o.sats for o in counted if _settle_condition(o, snap.speed_policy))
        if confirmed >= threshold:
            status = "settled"
            exception = "paid_over" if received > expected else "none"
            held = "pos_closed" if snap.pos_closed else "none"
            target = "done" if held == "none" else "pending"
            settled_outputs = [output_name(o) for o in counted]
        elif now >= snap.monitoring_ends_at:
            status, target = "invalid", "error"
        else:
            status, target = "processing", "pending"
            exception = "paid_over" if received > expected else "none"
    elif full_out is not None:
        # 5. Late. The full amount arrived after expiry, or an Expired payment got the full
        # amount later: it stays Expired, Paid late, until the merchant clicks Mark settled.
        status, exception, target = "expired", "paid_late", "cancel"
    else:
        # 6. Not paid in full. A payment that was Processing and lost its transaction goes back
        # to New, and the Odoo transaction stays as it is.
        partial = "paid_partial" if received > 0 else "none"
        keep = snap.odoo_target if snap.odoo_target in ("draft", "pending") else "draft"
        if now < snap.expires_at:
            status, exception, target = "new", partial, keep
        elif waiting and now < snap.monitoring_ends_at and status == "new":
            status, exception, target, delayed = "new", partial, keep, True
        else:
            status, exception, target = "expired", partial, "cancel"

    # 7. Watching
    settled_names = set(settled_outputs)
    watching = now < snap.monitoring_ends_at
    if not watching and status == "settled":
        for output in outputs:
            at_settlement = output.counted_at_settlement or output_name(output) in settled_names
            needed = COINBASE_MATURITY if output.coinbase else WATCH_CONFIRMATIONS
            if at_settlement and not _dropped(output) and output.confirmations < needed:
                watching = True
                break

    # 8. Next check
    seconds = CHECK_SECONDS_WATCHED if status in ("settled", "invalid") else CHECK_SECONDS_ACTIVE
    next_check_at = now + datetime.timedelta(seconds=seconds)
    # The payment is due again by the next moment the scheduled check is triggered for, so the
    # run at that moment checks it: a New payment one minute before expiry and at expiry, every
    # payment at the end of monitoring.
    moments = [snap.monitoring_ends_at]
    if status == "new":
        moments = expiry_checks(snap.expires_at) + moments
    next_check_at = min([next_check_at] + [moment for moment in moments if moment > now])

    events = []
    if status != snap.status:
        events.append("status:%s>%s" % (snap.status, status))
    if exception != snap.exception:
        events.append("exception:%s>%s" % (snap.exception, exception))
    if held != snap.held:
        events.append("held:%s>%s" % (snap.held, held))
    return Result(status, exception, held, target, delayed, watching, next_check_at,
                  settled_outputs, events)
