"""Transaction finality (lock time and sequence rules)."""

LOCKTIME_THRESHOLD = 500000000
SEQUENCE_FINAL = 0xFFFFFFFF


def is_final_values(locktime, sequences, next_height, mtp):
    """Final when every sequence is final, or the lock time is 0 or already passed.

    `next_height` is the agreed tip height + 1 and `mtp` the median time past of
    the agreed tip. Comparisons are strict.
    """
    if all(seq == SEQUENCE_FINAL for seq in sequences):
        return True
    if locktime == 0:
        return True
    if locktime < LOCKTIME_THRESHOLD:
        return locktime < next_height
    return locktime < mtp


def is_final(tx, next_height, mtp):
    return is_final_values(tx.locktime, [i.sequence for i in tx.inputs], next_height, mtp)
