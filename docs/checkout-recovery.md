# Checkout recovery authority (issue 116)

## Current Source Status

The Phase 1 recovery implementation merged in PR #119 at `d3cc3ab`.
The dated draft reviews below are retained history, not current merge blockers.
Hosted EP acceptance remains separate. PR #118 adds optional email admission on
top of that ledger; see the [maintainer contract](checkout-admission-recovery.md)
for frozen recovery versus fresh creation, Customer errors and activation gates.

## Historical Draft Qualification

### 18 December publication qualification

Final actual-diff Astra review of the initial published candidate reproduced
three blockers despite its green local suite: eager Worker price resolution on
known-session recovery, contradicting final provider snapshots, and stale
pre-await lease timestamps. Corrections defer catalogue loading to creation,
validate immutable provider facts and monotonic terminal observations on each
read, and refresh ownership fences before mutation and dispatch. A committed
unknown submission boundary stays unknown even when dispatch is prevented.
These are refreshed application-clock checks with owner-token/generation CAS and
post-commit dispatch verification, not a database-clock execution deadline or an
atomic database/provider transport guarantee. A queued D1 write may commit after
its observed deadline; that does not authorize a replacement submission. Positive
session/redirect evidence remains immutable and generation fences reject a
successor owner's conflicting write. No claim of global provider CAS is made.
Typed invoice-policy rejection preserves non-retryable prepared authorization
blocks without reporting fresh merchant policy failures as buyer input errors.
An empty saleable catalogue no longer blocks a confirmed GEL return.

The corrected local suite passes 1,361 Python tests (one existing optional skip)
and 273 Node tests. All 15 original independent synthetic probes cease reproducing
their findings. These fixes still require final review and exact-revision CI;
neither previous review approval nor previous CI qualifies a changed revision.
The follow-up review also reproduced a subtotal-equality regression for
discounted and fully discounted confirmed purchases. Totals are now validated as
nonnegative integers, not assumed equal to the pre-discount line subtotal.
Both storage backends cover receipt and cryptographically verified browser-proof
recovery after a sealed-before-attachment interruption and confirmed settlement.

The completed automated review also prompted bounded corrections to targeted
reconciliation backoff, contention phase reporting, example gateway verifier
configuration and browser guidance/confirmed-return recovery. Missing gateway
verification now fails before order persistence or provider creation. Explicit
targeted reconciliation bypasses scheduled backoff, not an active lease; ordinary
scheduled eligibility and per-claim attempt counting remain unchanged. Targeted
failures preserve an earlier existing future scheduled deadline instead of
postponing it; due/new-row and ordinary scheduled failures keep normal retry rules.
Verifier prerequisites cover fresh preparation, prepared submission and known
session resume before provider reads/writes; already-issued replay remains intact.
Valid saved UI retry guidance is clamped to its advertised delay (at most 300
seconds), not discarded when a clock rollback crosses that boundary. The effective
deadline is remembered per loaded attempt and original guidance record; repeated
reads cannot extend it, later clock rollback can only shorten it, and genuinely new
HTTP guidance replaces it. A fresh module may establish another bounded wait.
This is not a global elapsed-time guarantee across reloads. Invalid fields retain
conservative guidance. Reading guidance writes no storage or purchase authority.
Fresh provider-policy rejection reports blocked/unresolved guidance, not a false
known submission, while retaining the same browser request across potential races.
These additional changes require fresh exact-revision review and CI.

The staged local candidate was copied into an isolated publication worktree;
the original working copy remains untouched. Fresh local verification passed
1,304 Python tests (one existing optional skip), 260 Node tests in preview mode,
20 production-mode storefront tests, and 109 focused recovery regressions.
The Python subprocess environment explicitly selects this worktree's source.
These are synthetic local checks, not Stripe TEST or installed EP acceptance.

The operator regression expectations now include commerce migration 0014 and
assert its exact ledger path and empty attempt table. Final Astra and Claude
actual-diff review and hosted CI are required before merge.

Migration ordering is deliberate: this recovery change owns
`0014_checkout_creation_attempts.sql`. The independently reviewed checkout-email
policy PR #118 must be rebased after recovery acceptance and its unapplied
admission migration renumbered to 0015. Neither migration has been applied to EP
by this qualification. Combined tests must cover changed prices and admission
policy together before hosted activation. PR #118 stays draft in the meantime.

No provider requests, hosted migrations, production changes or sale-hold
activation are included. The dated local notes below preserve earlier review
history; their historical holds do not substitute for current review evidence.

### Second frozen-review corrections (local, awaiting independent re-review)

Cleanup now uses only the original owned claim, never credentials from a later
load; fenced best-effort release cannot mask the primary result. Terminal work
finishes before its single cleanup. Compatible confirmed/expired settlement is
accepted by forward mirror repair without redirect issuance or state rewind.
Immediate reconciliation propagates transient lookup failure separately from
projection/integrity rejection. The final pre-transport commercial check maps to
authorization_blocked; a unique-request loser repeats preflight using the winner's
recorded invoice policy. The worker retains that verification callback even when
the currently configured invoice policy is off.

Gateway recovery validates observed Session projections before mutation, pre-reads
and validates the exact PaymentIntent before mirroring, and mirrors only the
verified cr_ projection. Final Session identity/reference/nonce/projection/status
and URL are read again after sealing/mirroring; complete/expired take the terminal
path rather than navigating the prior URL. This is not a global provider CAS or
a guarantee against unobserved concurrent provider writes. Positive session-ID
checkpointing gets one bounded retry of identical local evidence while the create
response remains available; the provider create is never repeated. ID-only Prices
are resolved consistently in the real retriever, and explicit port zero no longer
normalizes to HTTPS port 443.

Worker error attempt_state values now use the existing client vocabulary
(unresolved/submission_unknown rather than invalid/conflict), and generic 503
responses are typed, conservative and no-store. No frontend files were edited.
Missing/uncomputed applied taxes remain unknown applied-tax evidence, NOT missing
required create configuration when trusted form/checkpoint/preflight authority is
already established. The unused terminal not_submitted service path remains as
described below; ordinary local failures retain prepared retry authority.

The repro-based regression module test_backend_review_frozen.py passes 29 cases,
including successor-lease cleanup, late authorization, stale invoice winner,
checkpoint conflict/retry, genuine reconciliation after seal crash, split Session
reads, conflicting PI metadata, terminal readback, transient reconciliation,
observable invoice/identity contradictions and ID-only Prices. Final full Python
verification: 1304 passed, 1 skipped in 25.91s, no exclusions. Ruff and diff checks
pass. Migration 0014 is unchanged. Backend source/tests are frozen again for
independent actual-working-tree re-review; the previous staged snapshot has NOT
been refreshed by this worker. No commit/provider/hosted migration/deployment.

The corrected design received approval to implement locally. The candidate now
contains an additive attempt ledger, fenced submission/checkpoint/resume paths,
current commercial authorization for potentially fresh creation, authenticated
known-session recovery, terminal 200 status/proof/receipt responses, and explicit
worker recovery codes. Client files are owned by a separate worker; this native
implementation does not claim their independent review is complete.

An initial ledger review found ownership-reload, race-loser, unfenced attachment,
issuance, mirror-evidence, preparation-validation, release and exported-schema
defects. Corrections are implemented locally and awaiting re-review, not accepted
on the strength of test counts. No commit, deployment or provider request occurred.

Local pre-transport failures retain a positively prepared attempt for retry under
the same order/request/key after reauthorization. The service does not terminalize
those failures into not_submitted and then invent a replacement attempt. That
terminal negative-evidence state exists in the ledger API, but automatic successor
allocation is not exposed in this phase. Unknown submissions never become safe
through lease expiry or generic exceptions. Historical unknown/no-ledger orders
remain unresolved; no legacy-ID adoption or discovery implementation was added.

The gateway now checkpoints a valid session ID before URL validation/sealing.
Known sessions can resume under historical invoice/purchase snapshots without
current sale authorization. Invoice applied-tax absence is neither an automatic
failure nor independent proof of unobservable create-time settings: the trusted
checkpoint, immutable exact form and successful recorded-policy preflight establish
that boundary; observable contradictions hold recovery.

The ledger source and migration remain aligned; migration 0014 SHA-256 remains
ddaac14f96ee4323183cc8ff890a9daf2f069a2d9e67048b1d31db14947a0073.
The parent's independently reported Wrangler 4.127.1 local DDL/rollback proof
qualifies local schema behavior only, not service CAS or hosted REST behavior.
The focused backend run passed 174 tests. The post-review full Python suite passed
1274 tests with 1 skipped in 26.37s, with no test exclusions. The local Wrangler
rollback test is included. The earlier full run passed 1236 tests with 1 skipped
in 24.82s, before review corrections/additional race tests. Ruff and diff checks
pass. These are synthetic/local results, not independent acceptance of the diff.

Implementation files: attempts.py/attempt_schema.py and migration 0014; store.py;
checkout.py/errors.py/models.py; gateway.py/stripe.py/stripe_recovery.py;
reconciliation.py; worker.py. Synthetic regressions are in test_creation_attempts,
test_creation_races and test_attempt_review_regressions, with existing invoice,
checkout, Stripe, handover, D1 and worker tests updated for the corrected contract.

Provider/hosted behavior, live mode, discovery, historical unknown-order adoption,
sale-hold activation and deployment remain unqualified and out of scope. Existing
operator migration/checksum/build guards are reused without a new schema service.

The initial containment experiment is REJECTED as a final fix.
It blocks every recorded no-redirect retry, including definite pre-provider
failures under unchanged terms, and can permanently strand normal clients.
The worker returns an ordinary 409 without an actionable recovery contract.
Passing tests of that behavior do not establish acceptance or close issue 116.
The patch was archived and removed from source/tests as recorded below; it is
a review artifact, not a release candidate. No further code or
test changes until the corrected state/gateway design receives peer review.

## Baseline gaps at HEAD 0c32772 (historical)

- PaymentGateway exposes create_checkout only, without typed submission outcomes
  or a non-creating recovery contract. Generic failures do not establish absence.
- StripeApiClient exposes GET/POST; StripeCheckoutSessionRetriever retrieves by
  known session ID and paginates line items. No session-discovery adapter exists.
- The initial create POST contains neither order correlation metadata nor
  client_reference_id. Correlation metadata is written only after the response.
- StripeCheckoutGateway creates, signs metadata, updates Session metadata,
  optionally mirrors PaymentIntent metadata, then returns. CheckoutService stores
  the session ID only afterward. Sealing/mirroring failures lose an ID already
  known inside the gateway; response loss may leave no locally known ID at all.
- session_created and sealed are schema states, not durable gateway checkpoints.
- Scheduled reconciliation selects persisted external_session_id values only.
  Webhook settlement also requires the existing local session binding and cannot
  currently repair unknown-ID orders automatically.
- Store leases do not distinguish never submitted from possibly submitted.
  Lease expiry alone cannot authorize another create or prove provider absence.
- The storefront retains a frozen attempt on 409 but has no distinct unresolved
  recovery state. On HTTP 400 it deletes the attempt, so recorded-order commercial
  blocks must not be represented as ordinary validation rejection.

Stripe supports paginated Checkout Session listing with created-time filters,
but no documented order-reference filter or Checkout Session Search API. An
idempotent POST can create when the first submission never arrived; Stripe can
also prune idempotency keys after at least 24 hours. Neither replay nor a list
with no match establishes authoritative absence.

References: [Session listing](https://docs.stripe.com/api/checkout/sessions/list),
[Search support](https://docs.stripe.com/search),
[Idempotency](https://docs.stripe.com/api/idempotent_requests).
Documentation was inspected without provider API requests.

## Proposed native contract and phases

### Phase 1: submission evidence and known-session recovery

Introduce durable submission evidence distinguishing not_submitted from
submission_unknown, alongside session_created, sealed, and redirect_issued.
Atomically record submission intent before transport. A crash after that boundary
is uncertain even if no bytes might actually have been sent. Exact schema and
transition design require review; this document does not authorize a migration.

Expose typed gateway outcomes: KnownNotSubmitted, SessionKnown(session_id), and
OutcomeUnknown. Only local validation or transport evidence proving no submission
can yield KnownNotSubmitted. Generic exceptions, timeouts, malformed responses,
and an expired lease are not such evidence. Persist any definitive negative
evidence with fenced ownership before permitting another attempt.

Before every potentially fresh create, validate current product existence,
activity, quantity policy, price ID, amount and currency against the recorded
snapshot. Known-not-submitted orders under unchanged authorized terms can retry
the same order/request with fenced leases. Changed terms block creation without
rewriting the purchase snapshot or resetting the request ID. Define and test the
authorization point against the runtime catalogue; do not claim a cross-publish
transaction that the current architecture does not provide.

Checkpoint a returned provider session ID before sealing. Recovery retrieves and
validates that exact session, resumes sealing/mirroring, and only then issues a
redirect. Never repeat create to repair these stages. Known issued redirects
continue to replay under frozen terms through holds, retirement and price changes.

### Phase 2: authoritative uncertain-outcome reconciliation

Add durable server-generated order/attempt correlation to the initial create POST
for future submissions. Define a non-creating discovery result contract with
found, unresolved/no-match, ambiguous, and retryable-lookup-failure outcomes.
No-match must not mean safe-to-create.

Extend existing reconciliation scheduling to unknown-ID orders with persisted
pagination, bounded work, leases and backoff. Scan provider list results, retrieve
candidates and validate correlation, environment, exact lines and immutable order
facts before binding a unique session. Correlation is not permission to settle:
retain projection sealing and existing settlement validation. Review how initial
correlation is authenticated and how webhook binding can safely share this logic.

No match, multiple matches, inconsistent evidence or lookup outage preserve the
same unresolved order/request. Do not declare failure, reset IDs, or create a
replacement session. There is no proposed automatic absence authority here.

### Required within Phase 1: client and worker recovery contract

Return distinct machine-readable states for active creation, reconciliation
pending, commercial authorization blocked, and true idempotency conflict, with
bounded retry guidance. Preserve the frozen request, snapshot and browser
verifier; poll/resume that same request. Do not clear recorded attempts on policy
blocks or uncertainty. Expose a truthful unresolved state rather than an endless
ordinary retry message. State/gateway, scheduler and client changes must be
qualified together before calling uncertain recovery complete.

## Historical uncorrelated orders

Existing unknown-ID orders may have been created without any initial correlation.
Listing sessions with matching time/price/cart is not reliable order identity.
Automatic discovery for these orders may therefore be impossible. Preserve them
unresolved for evidence-based investigation; do not backfill invented provider
authority, recreate, rewind data, or reset IDs. Existing sealed sessions with
verifiable correlation may permit positive recovery only after the binding path
is reviewed. This is a residual limit, not permission to discard historical rows.

## Reviewed Phase 1 contract

The sections below record the reviewed contract; implementation status and limits
are above. Phase 1 includes worker/client states and known-ID recovery, but NO
listing, scanning, discovery or unknown-ID webhook adoption. The archived rejected
source/test changes are not this implementation.

### Additive DDL against the actual current schema

Baseline migrations ended at 0013. orders already freezes invoice_creation_enabled
and invoice_policy_json; checkout_sessions has the five states listed above,
unique external_session_id, projection_nonce, lease_expires_at and creation_attempt.
Do not reinterpret creation_attempt or an expired old lease as submission proof.
Migration 0014 SQL below is identical for SQLite and D1. It is implemented as
source and exercised only in synthetic local databases. SQLite's exported SCHEMA
includes the same definitions; fresh and upgrade parity is tested through real
database inspection. No UPDATE/INSERT backfill accompanies this DDL. No hosted
migration execution is authorized.

```sql
CREATE TABLE checkout_creation_attempts (
  attempt_id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL REFERENCES checkout_sessions(order_id),
  attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
  phase TEXT NOT NULL CHECK(phase IN
    ('prepared','not_submitted','submission_unknown','session_known','sealed','issued')),
  spec_json TEXT NOT NULL CHECK(json_valid(spec_json)),
  spec_digest TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  environment TEXT NOT NULL CHECK(environment IN ('test','live')),
  binding_nonce TEXT NOT NULL UNIQUE,
  owner_token TEXT,
  owner_generation INTEGER NOT NULL DEFAULT 0 CHECK(owner_generation >= 0),
  lease_until INTEGER,
  submitted_at INTEGER,
  session_id TEXT UNIQUE,
  payment_intent_id TEXT,
  response_pi_state TEXT NOT NULL DEFAULT 'unobserved'
    CHECK(response_pi_state IN ('unobserved','absent','present','invalid')),
  session_url TEXT,
  negative_reason TEXT CHECK(negative_reason IN
    ('local_validation','local_configuration','local_preparation')),
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(order_id, attempt_no),
  CHECK((owner_token IS NULL) = (lease_until IS NULL)),
  CHECK((phase IN ('prepared','not_submitted') AND submitted_at IS NULL
         AND session_id IS NULL AND session_url IS NULL)
     OR (phase='submission_unknown' AND submitted_at IS NOT NULL
         AND session_id IS NULL AND session_url IS NULL)
     OR (phase IN ('session_known','sealed','issued') AND submitted_at IS NOT NULL
         AND session_id IS NOT NULL)),
  CHECK((phase='not_submitted') = (negative_reason IS NOT NULL)),
  CHECK(payment_intent_id IS NULL OR session_id IS NOT NULL),
  CHECK((session_id IS NULL AND response_pi_state='unobserved')
     OR (session_id IS NOT NULL AND response_pi_state!='unobserved')),
  CHECK((response_pi_state='present') = (payment_intent_id IS NOT NULL)),
  CHECK(phase NOT IN ('sealed','issued') OR response_pi_state IN ('absent','present')),
  CHECK(phase!='issued' OR session_url IS NOT NULL)
);
CREATE UNIQUE INDEX checkout_one_live_creation_attempt
ON checkout_creation_attempts(order_id) WHERE phase!='not_submitted';

CREATE TRIGGER checkout_attempt_immutable_identity
BEFORE UPDATE ON checkout_creation_attempts
WHEN NEW.attempt_id IS NOT OLD.attempt_id
  OR NEW.order_id IS NOT OLD.order_id OR NEW.attempt_no IS NOT OLD.attempt_no
  OR NEW.spec_json IS NOT OLD.spec_json OR NEW.spec_digest IS NOT OLD.spec_digest
  OR NEW.idempotency_key IS NOT OLD.idempotency_key
  OR NEW.environment IS NOT OLD.environment
  OR NEW.binding_nonce IS NOT OLD.binding_nonce
  OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.submitted_at IS NOT NULL AND NEW.submitted_at IS NOT OLD.submitted_at)
  OR (OLD.session_id IS NOT NULL AND NEW.session_id IS NOT OLD.session_id)
  OR (OLD.session_id IS NOT NULL
      AND NEW.payment_intent_id IS NOT OLD.payment_intent_id)
  OR (OLD.session_id IS NOT NULL
      AND NEW.response_pi_state IS NOT OLD.response_pi_state)
  OR NEW.owner_generation < OLD.owner_generation
BEGIN SELECT RAISE(ABORT, 'attempt identity is immutable'); END;

CREATE TRIGGER checkout_attempt_monotonic_phase
BEFORE UPDATE OF phase ON checkout_creation_attempts
WHEN NOT (NEW.phase=OLD.phase
  OR (OLD.phase='prepared' AND NEW.phase IN ('not_submitted','submission_unknown'))
  OR (OLD.phase='submission_unknown' AND NEW.phase='session_known')
  OR (OLD.phase='session_known' AND NEW.phase='sealed')
  OR (OLD.phase='sealed' AND NEW.phase='issued'))
BEGIN SELECT RAISE(ABORT, 'invalid attempt transition'); END;

CREATE TRIGGER checkout_attempt_no_delete
BEFORE DELETE ON checkout_creation_attempts
BEGIN SELECT RAISE(ABORT, 'attempt evidence cannot be deleted'); END;
```

Only the store creates ledger rows: INSERT must use phase=prepared, NULL evidence,
and attempt_no=1 or preceding not_submitted attempt_no+1. Existing unclassified
orders cannot receive that first prepared row. Creating a new order, session row,
and first attempt must be ONE transaction/SQLite commit or atomic D1 batch. A
unique-request race loser loads the winner; it cannot mint an attempt for it.
Database checks protect local combinations; store CAS protects cross-table facts.
No authorization decision relies on an unguarded application read.

### Legal combinations, CAS and crash semantics

- prepared: checkout_sessions.state=creating, no external ID/redirect. This is
  positively new Phase 1 preparation, not an inferred status of a legacy row.
- not_submitted: terminal evidence for this attempt; no transport invocation ever
  occurred. A new attempt may follow on the SAME order/request only after current
  authorization, with a new attempt key. Never recycle or rewind this ledger row.
- submission_unknown: transport may have run; no successor attempt/create allowed.
  Existing session row remains creating. Lease expiry does not change this fact.
- session_known: exact session ID is checkpointed in the ledger. Mirror that ID
  and session_created into checkout_sessions before any sealing/settlement work.
- sealed: verified Session metadata plus required PaymentIntent mirror are done;
  mirror state=sealed. No redirect exposed yet.
- issued: attach_redirect uses its existing transition/outbox behavior, then mark
  ledger issued. This is replayable. Settlement pending/confirmed/expired is an
  orthogonal monotonic fact; never reset it to make these combinations fit.

Claim an eligible prepared/session_known/sealed attempt with UPDATE WHERE
attempt_id=?, phase=?, owner_generation=?, and lease_until IS NULL OR <=now;
set a fresh random owner_token, generation+1, lease_until=now+lease_seconds.
All owner mutations additionally require that token, generation and unexpired
lease. Check affected rows ==1 (SQLite rowcount; D1 meta.changes). Retry a CAS
loser by reading state, never by assuming ownership. Never use D1 batch position
alone as success: zero-row conditional writes are not transaction failures.

The final before-transport CAS is prepared -> submission_unknown, submitted_at=now
with the owner fence. Invoke transport ONCE only after its commit is confirmed.
Ambiguous commit acknowledgement means reload; do not invoke unless this execution
positively knows it won the transition. Crash after commit but before invocation
is deliberately unresolved. Crash while still prepared can be reclaimed safely.
KnownNotSubmitted is permitted ONLY before invoking transport and while still
prepared; initially no network-error classification can produce this result.
Failure after the submission CAS, even before actual invocation, stays unknown.
Local failure may leave prepared retryable, or terminalize it as not_submitted
under the same fence. It never downgrades an earlier unknown attempt.

Checkpoint session_known with CAS WHERE phase=submission_unknown AND session_id
IS NULL, tied to the immutable attempt ID/spec digest and trusted create-response
evidence. A late positive from the original execution may advance this CAS after
lease expiry; it may NOT seize a lease, call create again or publish a redirect.
Identical duplicate evidence succeeds idempotently. Conflicting IDs are held as
an integrity incident, never overwritten. Browser-supplied IDs are not evidence.

Checkpoint the ledger first, then synchronize checkout_sessions via conditional
UPDATE WHERE order_id=? AND external_session_id IS NULL AND redirect_url IS NULL
AND settlement_state='pending', selecting the ledger's session_id via its exact
attempt_id and phase. A zero-row result requires reload: accept only the identical
binding, otherwise hold. A crash between ledger checkpoint and this mirror is
repairable from the ledger; do not return success until both agree. Recover this
forward-only mirror on every resume before existing settlement code is called.
The analogous sealed mirror cannot overwrite redirect_issued/expired state.
Crash after attach_redirect but before issued is repaired from the persisted
identical redirect; do not re-emit its outbox event. Never infer new submission
permission from mirror lag. These two-step repairs avoid D1 multi-write CAS
assumptions without needing a schema rebuild.

Legacy orders without ledger: replay an issued redirect first. No-ID rows remain
unresolved. A legacy known ID may resume only if authoritative retrieval and a
valid existing projection authenticate the exact binding; an unsealed legacy ID
without durable create evidence is held. Do not insert a safe prepared attempt
for any legacy row. Phase 1 does not repair unknown-ID historical orders.

### Gateway, retrieval and authentic binding

Replace the monolithic create_checkout orchestration with these internal contracts
(names proposed): prepare_create(order, runtime) -> immutable PreparedCreate;
submit_create(prepared, before_transport, checkpoint_session) -> SessionKnown or
OutcomeUnknown; resume_session(attempt, session_id) -> SealedSession. The service
owns store callbacks; the gateway cannot authorize a new attempt. KnownNotSubmitted
is a preparation result, not an exception reinterpretation after submit starts.
checkpoint_session is awaited immediately on receipt of a valid ID, even if URL is
missing; sealing cannot start before the checkpoint commits. If checkpoint fails,
do not retry create. Attempt local checkpoint again from the same response where
possible; on process loss the persisted submission remains unknown.

PreparedCreate.spec_json is canonical JSON of the exact encoded create form,
projection metadata, success/cancel URLs, environment, order ID, invoice flag/JSON,
and the expected PaymentIntent-mirror rule. spec_digest is its SHA-256. The
provider key is cartray-checkout-v2:<attempt_id>; retries never mutate that form.
Only not_submitted predecessors permit a new key, because they never invoked
transport. Phase 1 adds client_reference_id=attempt_id and a non-cr_ metadata key
cartray_attempt_nonce=binding_nonce on the initial POST. Preserve that correlation
during sealing. This is not scanning/discovery implementation and grants no
settlement authority. Do not add cr_ fields without updating the current verifier,
which rejects unknown cr_ keys.

Extend the current session retriever result (which currently lacks URL, reference,
PaymentIntent and invoice settings) with: url (nullable), client_reference_id,
payment_intent (nullable validated ID), success_url, cancel_url,
invoice_creation.enabled/invoice_data, billing_address_collection,
customer_creation, plus per-line tax-rate IDs and price tax_behavior. Keep the
existing ID, livemode, mode, status, payment_status, currency, amounts, metadata,
and fully paginated price ID/quantity/unit amount lines. Reject malformed or
truncated data; never silently default absent invoice/tax fields to matching.

For a Phase 1 known ID, authenticate by the durable trusted create-response
checkpoint AND authoritative server-side retrieval from the configured account
and environment. Require exact ID, attempt reference/nonce, mode=payment, line
facts, currency and recorded create/invoice configuration. Correlation alone is
not authentication; do not accept IDs from client input. Before issuing, require
open Session and provider URL passing the same trusted checkout URL policy on
fresh and recovered paths (currently no such explicit allowlist exists; see
review decisions). Completed/expired sessions go through existing authoritative
settlement/expiry handling, not an open checkout redirect or replacement create.
An incomplete or mismatching projection cannot be treated as already sealed.

Generate the existing session-bound Ed25519 projection from persisted metadata
and nonce, write Session metadata, retrieve/verify it, then mirror the exact sealed
metadata to the validated PaymentIntent when present. Persist payment_intent_id
atomically with session_id and response_pi_state at the response checkpoint.
Use absent/present/invalid to distinguish missing from malformed; unobserved is
legal only without a session ID. A malformed PI response cannot be
used to seal: retain the valid session ID with invalid/NULL PI, hold for investigation,
and do not claim the session ready. Missing PI preserves the existing no-mirror
rule; never search for one or adopt a later PI in Phase 1. Repeated
metadata updates on the SAME validated IDs are permitted. Conflicting existing
cr_ metadata is held, not overwritten. A failure resumes session_known; sealed is
recorded only after all required operations/verification. Existing issued redirect
replay remains first and does not depend on current signer availability.

### Invoice policy and invocation-time authorization

Do not rebuild an existing order from today's policy. Keep the recorded flag and
invoice_policy_json (including historical bare flag/NULL and free-order behavior).
Resolve the recorded JSON through InvoicePolicy.from_json and build its original
stripe_fields. For a potentially fresh create, repeat existing invoice_preflight
against the RECORDED policy and prices; current tax-rate inactivity blocks fresh
creation, it does not rewrite the invoice. For known-session resume, verify the
recorded settings/provider facts but do not apply current active-rate preflight
as permission to recover an already-existing session. A current merchant-policy
change must not switch that session's invoice settings or silently downgrade it.

CheckoutService is the invoking runtime authorization boundary. Immediately before
the submission CAS, with the prepared owner fence, compare every recorded item
against this invocation's compiled catalogue: present/active, quantity within
current max, identical Stripe Price, currency and amount. Require a fresh new cart
to use the current manifest; for a recorded attempt compare actual terms rather
than rejecting solely because unrelated catalogue version bytes changed. Retain
the original manifest/projection snapshot. Await invoice preflight before the
final local check/CAS, not after submission. Reauthorize on every prepared reclaim.
There is no live provider lookup for sale authorization and no distributed
transaction across runtime deployments; an old already-running invocation can
cross a concurrent catalogue publication. This bounded guarantee needs approval.

### Worker and exact storefront changes included in Phase 1

Keep POST /checkout and the successful 201 redirect/proof shape. All responses
are no-store, with CORS including exposed Retry-After where used. Error JSON adds
code, attempt_state, preserve_attempt, retryable and optional retry_after_seconds;
do not expose provider IDs, keys, ledger data or configuration in errors.

| HTTP / code | State and client action |
| --- | --- |
| 409 checkout_busy | active owner; preserve=true, retryable=true, retry after 2s |
| 503 checkout_retryable_pre_submission | positively prepared/not_submitted; preserve=true, retryable=true, retry after 2s |
| 409 checkout_outcome_unresolved | unknown/legacy ambiguous; preserve=true, retryable=false; no automatic create/poll loop |
| 409 checkout_resume_pending | known-ID sealing/lookup temporary failure; preserve=true, retryable=true, retry after 5s |
| 409 checkout_authorization_blocked | no submission and current terms reject; preserve=true, retryable=false; explain block without reset-ID action |
| 409 checkout_binding_conflict | inconsistent evidence; preserve=true, retryable=false; investigation required |
| 409 idempotency_conflict | payload mismatch; preserve=true, retryable=false; never replace saved payload |
| 400 checkout_invalid_request | malformed/new rejected request; preserve=true by default; no unsafe attempt deletion |

Unknown generic 5xx, malformed bodies and network timeouts always retain attempts;
they are not KnownNotSubmitted. Preserve=true even on 400 is deliberately simpler
than asserting absence after a raced request: Phase 1 removes HTTP-status-based
deletion altogether. Pre-request local validation should prevent malformed new
attempts. An explicit safe retirement/new-cart UX is outside this minimal phase;
do not present blocked or unknown orders as failed purchases.

In requestCheckoutRedirect, parse bounded error JSON before throwing and attach
the validated code/state/preserve/retry fields; retain checkoutStatus for existing
callers. Treat missing/unknown fields conservatively. In startCheckout, retain the
deadline behavior but classify timeout as unresolved locally, not server-known
failure. In createCheckoutAndStorePending remove the checkoutStatus===400 deletion
of volatileAttempts/storage. Persist a separate recovery state on the saved
attempt without changing phase=prepared/submitted, payload, verifier, snapshot,
revision or request ID. Never store an error object as attempt.checkout.

In mount storefront's submit/catch/render recovery path, show distinct preparing,
resuming known session, authorization blocked and outcome unresolved messages.
Only busy/pre-submission/resume states enable same-request retry after the stated
delay; bounded automatic retries (at most three per user action) stop visibly.
Browser uncertainty does not establish durable submission. Manual Resume sends
the identical frozen request, never a new ID. The server may create under current
authorization only when no recorded order exists or positive prepared authority
permits submission. Durable submission_unknown and ambiguous legacy orders never
authorize creation. This is "Resume the same checkout", not a read-only status
operation or a promise that the original HTTP request reached the server. Keep known
session checkout-status and receipt/proof handling unchanged. Do not navigate,
clear cart, or retire an attempt until existing successful handover or verified
settlement/expiry rules permit it. No new auth/status endpoint is proposed.

### Final review amendment: terminal session response and receipt access

This section supersedes any earlier implication that a terminal session should
return a redirect. Phase 1 remains TEST-only, like StripeApiClient's current key
restriction and checkout-access route. Runtime compiled-catalogue authorization
and conservative blocked UX are accepted boundaries, not open business decisions.

On known-ID recovery retrieve and authenticate the session first. status=open
alone can yield a checkout redirect; complete or expired must NEVER use its old
URL, even if one was checkpointed. For complete, invoke the existing reconciliation
validation/confirmation path with a store-issued reconciliation claim (extend
claim eligibility for this known-ID immediate resume, not fabricated webhook
events). Persist confirmed only under the existing paid/no_payment_required
predicate, verified projection and exact line/order checks. Complete but unpaid
remains pending; do not manufacture failure or permission to recreate. Expired
uses existing fenced reconciliation expiry; settlement remains monotonic.

Return HTTP 200 for a bound non-open session, after rereading persisted status:
`{"state":"pending|confirmed|expired","session_id":"cs_...",
"browser_proof":"optional existing-format proof"}`. No checkout_url. Include
receipt only when confirmed, using store.checkout_receipt exactly as /checkout-status
does, not resource URLs or a new capability. If validation/reconciliation cannot
establish a safe result return checkout_resume_pending or binding_conflict as
appropriate, never an expired redirect. pending here is a KNOWN session, distinct
from an unknown-ID submission. Existing issued-redirect replay remains unchanged;
this terminal branch governs authoritative resume, not a new status lookup on
every historical redirect replay.

Current /checkout-status is session-ID-based public status/receipt summary; it is
not resource authorization. Resource access remains POST /checkout-access with
exact proof/verifier/session_id, followed by its returned /order-access#token path.
exchange_browser_proof requires confirmed settlement, matching order/request
fingerprint and challenge, correct merchant/TEST environment, and time before
created_at+86400; issue_order_access also requires configured resources. Do not
extend that lifetime or bypass unavailable access configuration for recovery.

Generalize the existing _persisted_redirect proof-building helper to accept a
bound session without requiring redirect_url; check the same request fingerprint
and original challenge and use browser_proof unchanged. This does not need or
authorize attach_redirect for a terminal session. A proof may be issued while
pending, but exchange remains impossible until confirmed. Legacy no-challenge
requests and missing/invalid optional access configuration get no proof, as today.
Expired/too-old proof, disabled access or unavailable resources leave the existing
receipt summary/status available, not a new resource-access authority.

requestCheckoutRedirect must accept EITHER the existing 201 redirect shape OR
this 200 terminal/pending shape with valid session_id and enumerated state. The
success body must not be parsed as an error or require checkout_url. Save any
proof+verifier using existing handoverKey/saveReadback BEFORE retirement or return
navigation; persist attempt.checkout with state/sessionId and no URL. Navigate
checkoutRecoveryPath for this state-bearing result, not location.assign(undefined).
For known pending, reconcileKnownCheckout must retain that state-bearing result
and use /checkout-status, never fall through to a missing checkout.url. The existing
processCheckoutReturn polls, clears only a matching confirmed cart, and exchanges
the saved proof through exchangeBrowserHandover. Keep that sequence. Expired may
retire through existing finishBrowserAttempt without clearing the cart; confirmed
may retire only after handover proof has been saved. Preserve the public session
reference for refresh/retry of a lost exchange, as the return handler already does.

### Final review amendment: exact invoice retrieval and normalization

All proposed provider reads use Stripe-Version: 2025-09-30.clover, the value in
src/cartray/stripe.py. These are implementation contracts, NOT API calls made in
this review. Documentation consulted: [pinned Session object](https://docs.stripe.com/api/checkout/sessions/object?api-version=2025-09-30.clover),
[pinned line-item pagination](https://docs.stripe.com/api/checkout/sessions/line_items?api-version=2025-09-30.clover).
The expanded official Session-object markdown documents invoice_creation and
line_items.data.taxes, including taxes.rate. Browser extraction of nested fields
failed; the public documentation markdown was read directly, without API access.

GET /v1/checkout/sessions/{id} needs NO expansion for invoice_creation.enabled,
invoice_creation.invoice_data.custom_fields/footer/rendering_options,
billing_address_collection or customer_creation. payment_intent can remain a
nullable ID; do not expand an Invoice object or confuse Session invoice_data
with a generated invoice. Iterate ALL /{id}/line_items pages with limit=100,
starting_after and expand[]=data.taxes. The existing embedded price object supplies
price.id/unit_amount/currency/tax_behavior; if an ID-only price is encountered,
retrieve that exact /v1/prices/{id} (or explicitly expand data.price), never
invent its amount/tax_behavior. taxes is includable applied-tax information, not
a documented returned line.tax_rates configuration array. No data.taxes.rate
expansion is needed: rate is already an object when taxes is included.

Normalize the form's integer-indexed line fields to sorted price/quantity facts;
compare all pages as a multiset, not provider array ordering. Normalize tax-rate
percentage via finite Decimal(str(value)); bool is not an integer amount. Preserve
exact policy strings, field name/value pairs and price IDs. Do not compare entire
provider objects, defaults, null metadata, issuer, rendering template, description,
account_tax_ids, customer ID, or generated Invoice lifecycle fields that the
recorded form did not set. For explicitly set fields, absent/null is NOT a match.

Exact InvoicePolicy.stripe_fields expectations for non-NULL recorded JSON:

| Recorded create field | Authoritative Session/line comparison |
| --- | --- |
| invoice_creation[enabled]=true | invoice_creation.enabled is true |
| billing_address_collection=required | billing_address_collection == required |
| customer_creation=always | customer_creation == always |
| invoice_data custom_fields[0] Supplier/seller_name | custom_fields contains exactly the recorded two name/value pairs, order-insensitive; duplicate names fail |
| custom_fields[1] tax_id_label/tax_id_value | same comparison; no trimming or case folding |
| invoice_data footer | exact recorded footer |
| rendering_options amount_tax_display | exactly include_inclusive_tax |
| every line tax_rates[0]=policy.tax_rate_id | use applied-tax evidence as qualified below, NOT a nonexistent returned tax_rates field |

For policy lines with positive unit amount require price.tax_behavior=inclusive
and currency=policy.currency. Where applied taxes are returned, every rate must
match the recorded rate ID, inclusive=true, livemode=false, country and Decimal
percentage; ignore rate.active on EXISTING sessions. Do not require a positive
tax amount: zero/discounted/exempt results are possible. taxes null/[] on an open
or zero-tax line is not proof that configured tax_rates was absent. Preserve the
durable authenticated exact create form plus completed preflight as configuration
evidence; provider applied taxes corroborate it when present. Do NOT claim that
the read API independently proves an uncomputed manual-tax configuration. Missing
taxes despite requesting inclusion is unknown applied-tax evidence, not [] by
default. A legacy unsealed session without the durable form cannot gain authority
from this gap. Unknown/contradictory required evidence holds resume, not create.

invoice_policy_json=NULL, flag=true is the historical bare-flag contract: require
invoice_creation.enabled=true only for invoice settings, not required billing,
customer_creation=always, custom fields, footer or inclusive tax assumptions.
NULL, flag=false requires enabled=false; ignore unrelated invoice_data defaults.
Do not turn missing enabled into false. These branches still require normal
identity/line/currency checks. Free subtotal suppresses InvoicePolicy JSON in
_reconstruct_order; the explicit invoice_creation_enabled flag can still be true
under existing configuration. Use that RECORDED flag, do not force invoices off
just because amount is zero, and do not inject policy tax rates into free orders.
Provider fees/discounts/tax totals are not equated to recorded subtotal: preserve
the existing settlement predicate and line reconciliation rather than inventing
a new total-equality rule.

### Final review amendment: one fresh/resumed URL rule

Add a server-only checkout-origin setting, default https://checkout.stripe.com.
This is Stripe's hosted Checkout origin in the pinned Session examples, including
their nonempty URL fragment. It is not the merchant success/cancel origin. For
this TEST-only phase custom origin support uses ONE configured exact HTTPS origin,
never a request parameter, wildcard, suffix match or browser-supplied allowlist.
Validate configuration once: HTTPS, no username/password, no query/fragment, and
no path other than empty or /. Normalize host case and default port 443; compare
effective origin (scheme, host, port), rejecting all other ports unless that
explicit configured HTTPS origin specifies one. No additional DNS/provider call.

Apply the SAME helper to the initial create-response URL and every resumed open
Session URL: absolute HTTPS, nonempty host, no credentials, exact trusted origin,
no raw whitespace/control characters or backslash parser ambiguity. Require an
absolute path, but do not hardcode a Stripe path prefix/session-ID embedding.
Allow query and fragment as opaque provider-supplied bytes, including Stripe's
documented fragment; never interpret them as merchant redirect overrides, strip
them, merge browser parameters, or log their contents. Retain the exact validated
URL string. Reject network-path references, encoded-authority tricks and lookalike
hosts through parsing/origin comparison, not substring matching.

Before issuance, authoritative retrieval MAY replace the checkpoint session_url
for the SAME authenticated session ID under the owner CAS and this rule; a URL
is not immutable session identity. Never update after ledger issued or persisted
redirect_url is non-NULL. attach_redirect then freezes that validated URL and
existing issued replay returns its exact stored bytes without a new provider
request/revalidation against changed configuration. Terminal/null URLs never
undergo navigation validation and never authorize redirect issuance.

The three technical contracts above are now specified for final peer review, not
implemented or provider-qualified. Remaining uncertainty is evidence/fixture
qualification of these pinned response shapes, not a new merchant decision or
a universal publication cutover promise.

Phase 1 tests must include crash after every CAS/checkpoint/mirror, ambiguous D1
commit acknowledgement, stale owner before transport, late positive after lease
expiry, duplicate/conflicting session IDs, and all legal/illegal ledger states.
Verify same-terms prepared/pre-transport failure recovery, invoice NULL/bare flag/
snapshot cases, unknown never downgraded, issued redirect replay, session sealing
resume and exact client retention for every response above. Use synthetic provider
transports and both SQLite and local D1 mock. Existing unknown-ID orders remain a
documented Phase 1 limit; no test should claim that unresolved means reconciled.

## Proposed synthetic qualification

- SQLite and local D1-mock parity for every transition, CAS fence and crash point;
  lease expiry alone must never authorize uncertain submission replay.
- Known-not-submitted failures retry normally under unchanged terms; held,
  removed, changed-price and changed-quantity-policy offers reject fresh creation
  without snapshot mutation or request replacement.
- Response loss, malformed response, crash around submission, discovery outage,
  paginated no-match and multiple matches preserve uncertainty and never create.
- Known-ID failures before/during sealing or mirroring resume only that session;
  mismatched identity, environment, lines or metadata reject recovery.
- Issued redirects survive holds/retirement/price changes; settlement remains
  monotonic, with duplicate webhook/reconciliation and concurrent retry coverage.
- Client tests preserve attempts on pending/policy states, use retry guidance,
  and never silently reset IDs or clear unresolved purchases.
- Legacy uncorrelated orders remain unresolved without false-positive binding.
  Verify normal same-terms retry availability, not merely blocked-create safety.

All implementation qualification remains synthetic. Hosted D1/provider behavior
is not qualified; no deployment, provider requests, migrations, or production
changes are authorized. Native work does not block independent EP frontend
contract integration or authorize sale-hold activation.

## Rejected experiment cleanup

Verified /Volumes/Storage mounted with UUID
2B091315-E1F1-4D80-93B8-59DBEE8529F4. Retained the tracked HEAD diff as
/Volumes/Storage/Codex/EP/cartray116-rejected-20261216/rejected-tracked.patch
and the new test as test_checkout_recovery.py in that same directory. The copied
test SHA-256 matches its original:
e5eadc57d11027c125cca2a4f1ea55b48d249674c2fbf5defa777acb51e3e64b.
The retained patch SHA-256 is
9af230e7c15f87f8f900792b941aae4769aa52f993091e98731e4e4fb27fec49.

Used apply_patch to restore ONLY this experiment's changes to store.py,
test_checkout.py, test_d1_store.py, test_invoice_policy.py, test_invoice_snapshot.py
and remove the archived new test. Verified src/ and tests/ exactly match HEAD
0c32772b4d6829a47e29bfef70607a6294f738db. The sole remaining git status entry is
the untracked proposed docs/checkout-recovery.md; nothing staged or committed.
The earlier test results below describe the archived experiment, not a rerun of
the restored baseline. No implementation acceptance is implied.

## Review-artifact test results

The initial full run completed: 22 failed, 1197 passed, 1 skipped in 17.25s.
Twenty-one failures were old retry expectations; one required an absent local
Wrangler executable. Invoice tests were subsequently changed before the review
HOLD; those edits remain part of the rejected, uncommitted artifact.

After those edits, the focused run completed: 348 passed in 1.17s.
The broader run completed: 1218 passed, 1 skipped, 1 deselected in 17.67s,
using `uv run pytest -q --tb=short -k
'not test_wrangler_local_sql_file_rolls_back_and_preserves_fence'`.
The deselected test requires the missing local Wrangler executable. Ruff checks
on changed Python files and git diff --check passed. These results describe the
rejected containment artifact, not acceptance of this proposed design. No tests
were changed after the design-review HOLD instruction.
