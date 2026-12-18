ALTER TABLE orders ADD COLUMN email_admission_json TEXT
CHECK(email_admission_json IS NULL OR json_valid(email_admission_json));
CREATE TRIGGER orders_email_admission_immutable
BEFORE UPDATE OF email_admission_json ON orders
WHEN NEW.email_admission_json IS NOT OLD.email_admission_json
BEGIN SELECT RAISE(ABORT, 'email admission is immutable'); END;
CREATE TABLE checkout_customer_preparations (
  order_id TEXT PRIMARY KEY REFERENCES orders(order_id),
  request_json TEXT NOT NULL CHECK(json_valid(request_json)),
  prepared_at INTEGER NOT NULL
);
CREATE TRIGGER checkout_customer_preparation_no_update BEFORE UPDATE ON checkout_customer_preparations
BEGIN SELECT RAISE(ABORT, 'checkout customer preparation immutable'); END;
CREATE TRIGGER checkout_customer_preparation_no_delete BEFORE DELETE ON checkout_customer_preparations
BEGIN SELECT RAISE(ABORT, 'checkout customer preparation immutable'); END;
CREATE TABLE checkout_customer_bindings (
  order_id TEXT PRIMARY KEY REFERENCES checkout_customer_preparations(order_id), customer_id TEXT NOT NULL UNIQUE
);
CREATE TRIGGER checkout_customer_binding_no_update BEFORE UPDATE ON checkout_customer_bindings
BEGIN SELECT RAISE(ABORT, 'checkout customer binding immutable'); END;
CREATE TRIGGER checkout_customer_binding_no_delete BEFORE DELETE ON checkout_customer_bindings
BEGIN SELECT RAISE(ABORT, 'checkout customer binding immutable'); END;
