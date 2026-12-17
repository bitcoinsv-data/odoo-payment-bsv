-- disable Bitcoin SV payment provider
UPDATE payment_provider
   SET bsv_key_id = NULL,
       is_published = FALSE,
       bsv_connection_status = NULL
 WHERE code = 'bsv';
