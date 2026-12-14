# Invoice Policy Preparation

Status: default-off TEST implementation under qualification, not live activation
or merchant acceptance.
Related issue: https://github.com/mitchins/cart-ray/issues/112

`invoice_policy` is an optional, strict merchant configuration object. The
operator renders `CARTRAY_INVOICE_POLICY` only when explicitly configured. New
paid orders record the complete canonical JSON before contacting Stripe. Pending
retries and competing requests use the retained order's policy, not current configuration.
The public checkout payload cannot enable invoices. Existing fingerprints,
signed metadata and Stripe idempotency keys are unchanged.

When disabled, Stripe request bytes and default merchant identity hashes stay
unchanged. The earlier internal strict-boolean option remains a compatibility
contract, not a merchant activation path. Free orders do not acquire invoicing
or additional billing-address fields from the merchant invoice policy.

The configured policy supplies seller name, tax-ID label/value, a TEST inclusive
tax-rate ID, country/percentage, currency and invoice footer. Per-checkout custom
fields identify the supplier without changing account-wide business defaults.
Positive Prices must explicitly be inclusive, in the policy currency and TEST;
the configured rate must be active, TEST, inclusive and match the expected country
and percentage. Runtime preflight checks these before a new order is written.
Retries use only the already validated frozen snapshot and unchanged Stripe
idempotency request; they do not recheck mutable active-rate configuration and
strand a previously created Session after an ambiguous response.
No automatic tax registration or jurisdiction-determination engine is added.

Invoice-enabled paid checkout creates its Stripe Customer explicitly and requires
a billing address so buyer identity is collected. This is a provider billing
record, not a new website account or login requirement. Invoice correctness, including larger purchases, still
requires actual PDF qualification; a policy setting alone is not compliance evidence.

## Schema And Deployment Gate

Migration `0012_checkout_invoice_policy.sql` adds a non-null, default-off order
column and an immutable-policy trigger. Existing orders remain off, including
pending orders retried after a service configuration change. SQLite stores also
perform the equivalent additive upgrade on opening an older local database.

Migration `0013_checkout_invoice_snapshot.sql` additionally stores the complete
optional policy JSON. Existing orders retain NULL, never a new policy inherited
from current configuration. The existing immutable-order trigger protects it.

Updated D1 code requires migrations 0012 and 0013 **before** deployment, even if invoicing
remains disabled. This source change does not apply those migrations to any hosted
installation. Use the supported installation operator and a separately reviewed,
pinned deployment plan; do not substitute manual remote SQL.

The added columns do not require removing older data. Application rollback does
not remove columns or rewrite retained invoice decisions. Older code can ignore
invoice parameters on retry or remove purchased-invoice access: the operator must
reject incompatible targets while an invoice policy is configured/deployed,
invoice-enabled checkout creation is unfinished, or full invoice snapshots exist.
Use a compatible invoice-capable release or forward correction, never a D1 rewind.
Do not replay migrations or mutate an existing order to change invoice policy.

## Purchase Access And Delivery

The existing CartRay confirmation remains the only application email. Its existing
accountless order link also exposes the invoice when ready; no second sender,
email-provider configuration, invitation or retrospective receipt is introduced.
Stripe automatic-email settings remain unchanged. TEST cannot establish live
duplicate-email behaviour; that is a separate pre-live gate.

Invoice retrieval requires the same unrevoked merchant-scoped order capability
as purchased resources and a confirmed paid order. The provider Session must
match that order, and its expanded invoice must be TEST, paid, correct-customer,
correct-currency, and equal to the settled charged total. Supplier fields and
inclusive tax breakdown must agree with the frozen policy. Only exact approved
Stripe HTTPS PDF hosts can redirect from an authenticated POST; public checkout
status never exposes invoice/customer data.

Pending invoices and provider faults do not alter settlement or block receipts,
files or Reviews. They show a pending/unavailable invoice state and retry guidance.
Invoice reads do not change download allowances or email claims.

## Remaining Activation Requirements

- Approved merchant configuration and seller, GST and buyer requirements.
- An actual TEST invoice PDF with correct items and unchanged total.
- Qualified delivery behaviour without duplicate customer emails.
- Any applicable live fee approval and a separately authorised hosted release.

The preparation does not close issue #112 and remains a draft change until the
remaining review and qualification gates are satisfied.
