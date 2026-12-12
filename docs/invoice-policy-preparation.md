# Invoice Policy Preparation

Status: default-off source preparation, not invoice activation or merchant acceptance.
Related issue: https://github.com/mitchins/cart-ray/issues/112

`CheckoutService.invoice_creation_enabled` is an internal strict boolean. New
orders record its value before contacting Stripe. Pending retries and competing
requests use the retained order's value, not the current service configuration.
The public checkout payload cannot enable invoices. Existing fingerprints,
signed metadata and Stripe idempotency keys are unchanged.

When disabled, the Stripe request omits the invoice option. When enabled by a
future approved merchant integration, it adds only
`invoice_creation[enabled]=true`. This does not set GST treatment, approve seller
details, configure invoice delivery or qualify an actual invoice PDF.

## Schema And Deployment Gate

Migration `0012_checkout_invoice_policy.sql` adds a non-null, default-off order
column and an immutable-policy trigger. Existing orders remain off, including
pending orders retried after a service configuration change. SQLite stores also
perform the equivalent additive upgrade on opening an older local database.

Updated D1 code requires migration 0012 **before** deployment, even if invoicing
remains disabled. This source change does not apply that migration to any hosted
installation. Use the supported installation operator and a separately reviewed,
pinned deployment plan; do not substitute manual remote SQL.

The added column is compatible with the preceding application's explicit-column
order inserts and reads. Application rollback does not remove the column or
rewrite retained invoice decisions. Do not replay the migration or mutate an
existing order to change invoice policy.

## Remaining Activation Requirements

- Approved merchant configuration and seller, GST and buyer requirements.
- An actual TEST invoice PDF with correct items and unchanged total.
- Qualified delivery behaviour without duplicate customer emails.
- Any applicable live fee approval and a separately authorised hosted release.

The preparation does not close issue #112 and remains a draft change until the
remaining review and qualification gates are satisfied.
