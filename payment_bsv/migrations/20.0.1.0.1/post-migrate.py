"""Fill the new fields of the payments made before the update, and check each address once more."""


def migrate(cr, version):
    # Money that was counted before gets no note now. An open payment, and an Invalid one that is not
    # settled, get their notes later. Money that arrived after a payment was settled had no note.
    cr.execute("""
        UPDATE payment_bsv_output AS o SET noted = TRUE
          FROM payment_bsv_invoice AS i
         WHERE i.id = o.invoice_id AND o.counted AND i.status NOT IN ('new', 'processing')
           AND NOT (i.status = 'invalid'
                    AND COALESCE(o.confirmations, 0) < CASE
                        WHEN o.coinbase THEN 100
                        ELSE GREATEST(COALESCE(i.speed_policy, '1')::int, 1) END)
           AND NOT (i.status = 'settled' AND o.counted_at_settlement IS NOT TRUE)""")
    cr.execute("""
        UPDATE payment_bsv_invoice SET late_from = expires_at
         WHERE late_from IS NULL AND status != 'new'
           AND (status != 'processing' OR expires_at <= (now() AT TIME ZONE 'UTC'))""")
    cr.execute("UPDATE payment_bsv_invoice SET unusual = TRUE WHERE held != 'none' AND NOT unusual")
    # The payments above the limit of 50 are read once more, to write the note about them.
    cr.execute("""
        UPDATE payment_bsv_invoice SET other_txids = NULL
         WHERE id IN (SELECT invoice_id FROM payment_bsv_output GROUP BY invoice_id HAVING count(*) >= 50)""")
    # The watch of a payment could end while no data service answered. Every address is checked
    # once more, the newest first and 20 in a minute, so that open payments do not wait.
    cr.execute("""
        UPDATE payment_bsv_invoice AS i SET watching = TRUE, next_check_at = q.due
          FROM (SELECT id, (now() AT TIME ZONE 'UTC')
                       + ((row_number() OVER (ORDER BY id DESC) - 1) / 20) * interval '1 minute' AS due
                  FROM payment_bsv_invoice WHERE watching IS NOT TRUE) AS q
         WHERE q.id = i.id""")
