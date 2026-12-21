# Checkout admission and recovery contract

This is the maintainer contract for the optional checkout-email feature in
PR #118, on top of the merged creation/recovery ledger from PR #119. Source and
synthetic tests are not hosted Stripe acceptance or permission to activate it.

## Ownership

CartRay owns checkout admission, immutable order/Customer/Session bindings,
settlement and original-browser order access. Portal consumes authoritative
purchase evidence; it must not infer payment from a return URL or browser email.
Valet owns identity, memberships and entitlements. Portal owns verified-mailbox
customer sessions and authorised library/search presentation.

Checkout domain admission is not mailbox authentication, staff authority or an
entitlement. Email-delivery controls are independent. The shop can continue to
serve dummy files while Portal serves real private content to an authenticated,
entitled user. None of these boundaries requires a customer account in CartRay.

## Creation versus recovery

| Existing evidence | Permitted operation |
| --- | --- |
| No order | Apply current policy and commercial terms before preparation. |
| Frozen Customer preparation, no Session attempt | Reauthorise current terms and admission; resolve only the original Customer request/key within its replay window. |
| Prepared Session attempt, no submitted Session | Reauthorise current terms and admission before the original Session submission. |
| Submission outcome unknown | Preserve the original request and evidence; do not create another Session or change its key. |
| Known Session | Recover that identity under its frozen purchase/admission facts, without new creation or requiring the current catalogue to contain the product. |
| Persisted redirect | Return the existing recorded redirect/proof, not a new checkout. |

A later policy tightening or price change does not retroactively change a known
Session or its settlement contract. It does block potentially fresh Session
creation under obsolete facts. Recovery still rejects a changed cart/request or a
different submitted email; omission may use the frozen admitted email. Orders
created before admission was configured do not gain invented admission evidence.
The activation plan must explicitly reconcile pre-existing provider sessions.

`CheckoutService._admit_email` validates frozen identity for recovery;
`_authorize_creation` applies current admission and commercial facts at creation
boundaries. `StripeRecoveryMixin` validates provider identity and exact recorded
facts. Settlement compares the authoritative email to the frozen admission, not
to a newly tightened policy.

## Customer errors and operator recovery

The Customer POST is distinct from the Session POST. A Customer timeout may be
retried only with the exact persisted request and idempotency key, within the
existing less-than-23-hour preparation window. A retry does not reset that clock.

An API v1 Customer POST returning a provider 5xx is reported as
`checkout_outcome_unresolved`, `attempt_state=prepared`, `preserve_attempt=true`,
`retryable=false`. Stripe may retain that error under the idempotency key; a
two-second retry promise is misleading. Keep the preparation, do not invent a
new Customer key, and escalate to the CartRay release/operator owner. This does
not establish a known Session or a failed payment. A Customer 429 remains a
bounded identical retry; network timeout and known-Session recovery retain their
existing distinct behavior.

Customer-facing guidance for this `prepared` nonretryable unresolved outcome must
direct the buyer to contact the store without promising browser persistence:
receipt-only checkout may have no saved browser record. It must not invite another
checkout/resume, claim payment failed or clear the saved attempt. This is a
presentation rule, not new provider-creation authority or a relaxation of the
legacy-session activation gate above.
Native and GEL checkout controls show disabled assistance rather than a Resume
call to action for this state, including restored/empty-cart views.
The shared client rechecks this state under its browser lock before submission,
so an older tab cannot override another tab's saved assistance response.
If saving assistance failed, a subsequent call under that lock repairs only the
guidance on the same validated durable attempt. It keeps the contact-store
message, even if storage still fails, and sends no checkout POST. Already-durable
assistance is not rewritten. Reloading after successful repair retains assistance.
When saving assistance fails, native and GEL carts provide a separate **Save
checkout status** action. After restoring browser storage, use that action before
reloading. It calls a local-only repair under the same lock, checks the original
request identity and patches only its guidance. It cannot create or resume a
checkout, replace a request or overwrite a known Session. Checkout remains
disabled. Only a verified save reports that the status was saved and hides the
action; failed saves retain the contact-store guidance and retry action.
If a different checkout is already stored, the original assistance cannot be
saved over it. Keep both identities unchanged, remove the futile Save action and
direct the buyer to contact the store before reloading or starting another
checkout. Ordinary browser-only lost-response recovery keeps its existing
reload guidance; this exception applies only to the explicit store-help state.
Restoring storage alone cannot persist memory-only state; reloading before the
save succeeds can still lose that guidance. Receipt-only checkout has no promise
of browser persistence. Cancelled-return views use the same assistance guidance
as the cart.
Browser-only lost-response uncertainty retains same-request recovery guidance;
it is not itself positive evidence of a provider-declared Customer error.

The nonretryable response is client guidance, not a new persisted server hold state.
An explicit operator/API repeat can still issue the identical Customer request within the
original window; it cannot change the key or reset preparation time. Do not
describe this as a server-enforced ban on every repeated Customer POST.

The source exposes no general automatic unknown-ID reconciliation or operator
replacement command. Do not improvise SQL, delete the order, reset the request,
or tell the buyer to pay again. Authoritative provider reconciliation and any
new recovery operation require separately reviewed evidence and implementation.

Stripe documents API v1 cached responses, including 500 errors, and key removal
after at least 24 hours in its
[idempotency contract](https://docs.stripe.com/api/idempotent_requests).

## Qualification and activation

Run the combined synthetic suites for both storage backends, operator validation
and both storefront clients. Include changed price plus admission policy,
Customer response loss/5xx, unknown Session, known Session/issued replay,
unchanged invoice facts and changed-request rejection.

Before hosted activation, qualify actual Stripe TEST email locking, paid/free
checkout, invoice and available wallet behavior, provider permissions,
cancellation/retry and legacy-session cutover. Confirm the exact installed
merchant, database, migration ledger and composed EP publisher. Migration 0014
belongs to recovery and is unchanged; 0015 is the unapplied admission migration.
Do not describe source qualification or merge as hosted acceptance.

For EP, the approved intended domains are exactly `effectivepolicy.com.au` and
`mitchellcurrie.com`, without implicit subdomains. Their activation in Portal or
Valet does not mean checkout admission is already installed. Preserve the
standing non-production integrations after tests; do not disable them as cleanup.

## Maintainer escalation

Ritesh can diagnose Portal intake, validation, frozen mapping, command delivery,
Valet decision and library access using the Portal integration runbook. A change
to CartRay checkout preparation, provider recovery, signing schema or settlement
belongs to the CartRay release owner, not an ad hoc Portal workaround. Record
source versions and stable order/command identities, never secrets or customer
capability links, when escalating.
