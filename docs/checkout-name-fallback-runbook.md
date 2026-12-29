# Name Collection: Migration Window And Fallback

**Hosted migration HOLD.** This document and the offline proofs do not authorize
provider calls, purchases, migration, configuration changes, deployment or activation.
No hosted fallback has been performed or qualified by this work. #126 remains open
for hosted free-name acceptance; #117 remains separate for wallet acceptance.

## Contracts That Must Not Be Relaxed

- Migration 0016 is required before the new source, even with names off.
- Native `rollback` requires exact recorded/current migration-ledger equality and
  the existing suppression-key contract. A pre-0016 record is therefore ineligible
  after 0016, even with no named orders or configured intent.
- Omitting `checkout_name_required:false` preserves old decoding, not authorization
  to roll back across schemas. True remains frozen and requires a capable release.
- Resource/configuration hashes, credential fingerprints, retained artifacts,
  suppression identity, Reviews compatibility and post-purchase OFF checks remain
  independent gates. Do not rewrite inventory/ledger/release records or publish
  a Worker manually to bypass them. No D1 rewind or name-policy update on old orders.

## Before Any Hosted Migration

Use the existing protected installation and credential handoff paths; do not
print their contents, create new credentials, or create replacement cloud resources.
Retain the current source, actual active-version identities, inventory, keys,
merchant/configuration/resource fingerprints, schema ledgers and OFF receipts.
Use the currently installed operator for pre-migration diagnostics: the new
operator correctly rejects an old ledger as incomplete for its current source.
`pause` controls sending; it does not freeze checkout admission.

Before authorization, reviewers must accept all of these:

1. The actual pinned `4bdeb51f4d08e2e12327ea40558432ab8086c873` runtime operates
   default-off on the additive 0016 schema in isolation (repeatable proof below).
   This is source/schema evidence, not hosted/provider qualification.
2. The post-refactor isolated operator lifecycle passes, including real migration
   SQL, two distinct compatible OFF releases, actual operator rollback, restored
   config/version pointers and immutable named-attempt recovery.
3. A reviewed forward-fix source/artifact and response plan exist for the initial
   window. Name collection remains off. Existing unresolved provider outcomes
   must not be replayed or repaired as part of this preparation.
4. A separately approved hosted plan identifies candidate OFF source/artifact
   identities, selection criteria and protected evidence destinations. Future
   retained inventory indices cannot be known before deployment: resolve and
   verify A's actual index from the real inventory after the releases exist.
   Synthetic test commit/version IDs are never entered into a hosted inventory.

## Unavoidable Initial Window

`build()` calls `check_schema()` before constructing a release. The current
source cannot record a schema-0016 release against a hosted schema-0015 database.
There is no legitimate pre-migration trick to pre-record a same-ledger fallback.

After a separately authorized migration and before a compatible successor exists,
recovery is **qualified forward fix only**, not rollback to a pre-0016 record.
The current 4b runtime's isolated additive-schema compatibility is important in
this window, but does not eliminate the window or prove hosted recovery.

The first compatible OFF release A being deployed and verified does **not** make
it a meaningfully qualified fallback. Deploy a second distinct compatible OFF
successor, then actually roll back to A with the supported operator and verify
the resulting runtime. Only that establishes the real disable fallback before
enabling name collection. A successful guard-only check is insufficient.

## Supported Hosted Sequence: Plan Only

The following commands are **not authorized to run now**. `INSTALL` and `CREDS`
refer to existing protected paths. Each checkout must be independently reviewed,
clean and pinned; no source branch is switched underneath a live operation.

```sh
op() (
  cd "$1" || exit 1
  shift
  uv run --locked python modules/reviews/operator/operate.py \
    --directory "$INSTALL" --credentials "$CREDS" "$@"
)

# Existing installed operator; retain the baseline evidence privately.
op "$CURRENT_CHECKOUT" pause
op "$CURRENT_CHECKOUT" doctor
op "$CURRENT_CHECKOUT" receipt

# STOP: separate hosted migration/forward-fix-window authorization required here.
op "$APPROVED_0016_CHECKOUT" migrate

# A: compatible source, name policy still false, all sending OFF.
op "$APPROVED_OFF_A_CHECKOUT" build
op "$APPROVED_OFF_A_CHECKOUT" deploy
op "$APPROVED_OFF_A_CHECKOUT" verify
op "$APPROVED_OFF_A_CHECKOUT" doctor
op "$APPROVED_OFF_A_CHECKOUT" receipt

# Retain A's actual release ID, commit, versions and schema/OFF evidence here.
# This is not a preselected future inventory index.

# Distinct compatible OFF successor; this is still not permission to enable names.
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" build
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" deploy
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" verify
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" doctor
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" receipt

# NOW resolve A_INDEX from the actual retained inventory, matching the recorded
# A release ID, commit, versions, exact schema and OFF policy. Recheck immediately
# before rollback; do not invent an index or assume the default previous release.
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" rollback --release "$A_INDEX"
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" verify
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" doctor
op "$APPROVED_OFF_SUCCESSOR_CHECKOUT" receipt
```

Require exact restored A version IDs/configuration, unchanged resource and key
identities, retained orders/attempt bytes and checkpoints, OFF sending, intact
release inventory, and passing doctor evidence. Do not claim hosted rollback
proven from offline results or from merely recording/building A.

Native merchant-input builds fingerprint configuration into the release ID;
legacy profiles without merchant inputs use the source commit and reject reuse
of a cached commit under changed configuration. Obtain distinct approved source
identities where required; never edit a cached release or invent release records.

After real OFF fallback qualification, obtain separate approval for the existing
paused `reconfigure-catalogue` workflow with `checkout_name_required:true`, followed
by normal build/deploy/verify/doctor/receipt. Do not enable sending implicitly.
Then, only with separate provider TEST permission, qualify a new free LMS Session
and the existing single confirmation. Do not replay the previously settled order.
Source/CI acceptance alone never closes #126 or authorizes migration.

## Repeatable Offline Evidence

From the clean follow-up checkout, use only the locally available pinned Git
object; stop if it is absent. These commands export source into a disposable
local directory, not a hosted release or an operator inventory.

```sh
LEGACY=$(mktemp -d)
git archive 4bdeb51f4d08e2e12327ea40558432ab8086c873 src | tar -x -C "$LEGACY"
CARTRAY_PRE126_SOURCE="$LEGACY" uv run --locked pytest -q \
  tests/test_pre126_migration_window.py
uv run --locked pytest -q modules/reviews/operator/tests/test_name_fallback_rehearsal.py
uv run --locked pytest -q tests/test_attempt_encoding.py tests/test_checkout_name_collection.py
uv run --locked pytest -q modules/reviews/operator/tests/test_rollback_config_lookup.py
```

The legacy proof executes the actual archived runtime in a subprocess on the
complete migration-built schema, with a fake payment gateway: default-off free
checkout, load and retry retain one order/Session and the new database default 0.
Without the explicit archived-source path that optional test skips; a skip is not
successful legacy-runtime qualification.

The lifecycle rehearsal uses actual operator migrate/build/deploy/verify/rollback
methods and real SQL with the existing local fake cloud/build tools. It produces
synthetic release records naturally; it does not alter recorded schema ledgers.
It proves old-ledger rejection before publication, then A-off / OFF-successor /
accepted A rollback / B-on / incomplete TRUE attempt / A-off rollback / recovery.
Attempt bytes, digest, key, nonce and order remain fixed; no second Session or
duplicate release/order is created by recovery. Both Reviews profiles run.
Build artifacts, cloud version IDs and verifier responses are fake here: this is
not a compiled hosted Worker or a real hosted rollback qualification.

This isolated legacy-profile rehearsal has no `merchant_inputs` or post-purchase
configuration. Its direct config setting is test-only: it does not qualify the
merchant `reconfigure-catalogue`/retained-catalogue restore branch or the hosted
merchant's post-purchase OFF rollout. Existing full operator regressions retain
those safety checks, but are not an execution of that hosted profile. The future
hosted plan must qualify the actual merchant profile through its supported workflow.

The independent byte/SHA fixtures were captured from `4ab6fd8` before helper
extraction. They cover ASCII escaping of non-ASCII input, absent/false identity,
true distinction, and unchanged null/nonboolean preparation. Stored-byte,
digest, projection, key, nonce, type and enabled-policy checks remain tested.
The shared lookup keeps every source-matching legacy/catalogue snapshot in order,
without deduplication or choosing a winning policy. Policy predicates stay separate.
