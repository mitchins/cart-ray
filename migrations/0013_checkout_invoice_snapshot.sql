-- Presentation and tax parameters must remain stable under the original Stripe key.
-- NULL preserves the earlier default-off/bare-flag preparation contract.
ALTER TABLE orders ADD COLUMN invoice_policy_json TEXT
  CHECK(invoice_policy_json IS NULL OR
        (invoice_creation_enabled=1 AND json_valid(invoice_policy_json)));
-- The existing orders_are_immutable trigger protects this column as well.
