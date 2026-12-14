ALTER TABLE orders ADD COLUMN invoice_creation_enabled
  INTEGER NOT NULL DEFAULT 0 CHECK(invoice_creation_enabled IN (0,1));

CREATE TRIGGER orders_invoice_policy_immutable
BEFORE UPDATE OF invoice_creation_enabled ON orders
WHEN NEW.invoice_creation_enabled != OLD.invoice_creation_enabled
BEGIN
  SELECT RAISE(ABORT, 'invoice policy is immutable');
END;
