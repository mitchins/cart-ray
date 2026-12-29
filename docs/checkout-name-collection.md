# Native Checkout Name Collection

Issue #126 records a hosted TEST free LMS order that settled and delivered its
email receipt, but had no name field and retained a NULL name. A card's billing
name does not establish contact-name capture on that free path.

## Merchant Opt-In

The native installation config accepts `"checkout_name_required": true`. Absent
or `false` preserves existing Checkout form bytes and merchant identity hashes.
The supported paused `reconfigure-catalogue` workflow accepts the same optional
boolean alongside the existing catalogue inputs. Omission during reconfiguration
retains the current choice; explicit `false` disables it for future orders.
No storefront name form, login, DOM patch or public buyer-controlled policy is added.

Only the source Worker receives `CARTRAY_CHECKOUT_NAME_REQUIRED="true"` when
enabled. Direct source configuration accepts only absent, `"false"` or `"true"`.
The setting is independent of email admission, invoices and order total.

On the existing pinned Stripe API `2025-09-30.clover`, enabled orders send:

```text
name_collection[individual][enabled]=true
name_collection[individual][optional]=false
```

For an admitted email's existing per-order Customer, the request additionally
sets `customer_update[name]=auto`. It retains that exact Customer and its admitted
email; no alternate Customer lookup/creation or email overwrite is introduced.
Without a bound Customer, name collection alone does not force Customer creation.
It does not enable business names, billing addresses, invoices or card collection.
Collected names remain native Stripe data; no new application PII record is added.

Official references: [name collection](https://docs.stripe.com/payments/checkout/name-collection),
[pinned create parameters](https://docs.stripe.com/api/checkout/sessions/create?api-version=2025-09-30.clover).

## Persistence And Rollback

Apply additive commerce migration `0016_checkout_name_collection.sql` through the
supported installation operator before deploying this source, even when off.
This change does not perform that operation on any installation. Existing orders
default off; new orders freeze the merchant choice before Customer preparation.
Immutable creation attempts carry the same choice. Configuration changes cannot
retrofit it onto retries, change their provider form or authorize another POST.
Default-off preparations omit the new spec key so pre-name-policy releases can
still decode them; a missing key decodes as false. Enabled preparations retain true.
Known-Session recovery checks that required individual-name collection remains
enabled and non-optional on the returned Session.

Release records include `checkout_name_collection_version=1` and the configured
boolean. Native rollback checks recorded order history and configured/deployed
intent before selecting an older release. An incapable target is rejected while
name-enabled orders or configured/deployed intent remain, even if current config
was disabled. Retained supported releases restore their own merchant choice.
Databases and existing orders are never rewound or edited to disable this policy.

The independent schema/key guard still applies: **a release recorded before 0016
is ineligible after 0016, even when name collection is off**. Default-off decoding
compatibility does not authorize native cross-schema rollback. See the
[migration-window and same-ledger fallback runbook](checkout-name-fallback-runbook.md).

## Qualification Boundary

Offline tests prove request construction and immutable recovery, not that a
hosted Checkout screen captured a real name. After separate review, migration,
deployment and merchant activation approval, qualify a new permitted free TEST
LMS Session: required native name input visible, admitted email unchanged, same
bound Customer, completed Session/Customer name retained, zero-value settlement
and the existing single confirmation delivered. Do not retry a settled prior order
to retrofit its name, or treat paid card billing-name entry as free-path proof.
