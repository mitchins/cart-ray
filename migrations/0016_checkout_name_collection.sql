-- Native Checkout contact-name collection is frozen per order, including free orders.
ALTER TABLE orders ADD COLUMN checkout_name_required INTEGER NOT NULL DEFAULT 0
  CHECK(checkout_name_required IN (0,1));
