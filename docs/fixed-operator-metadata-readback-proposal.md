# Fixed UAT Operator Readback

Implemented on a separate source branch based on merged main
`953c8f18bcc20836961020e9fefe6e91c4df6f06`. The endpoint is not installed remotely
by this change. No credential, migration, activation or provider operation has
run. The original proposal filename is retained to keep the source history clear.

## Preserve Existing Authority

The existing consolidated installation uses `database:commerce` for all four
migration namespaces. A metadata response must not attest its own database UUID
or name. Keep Worker versions, bindings, visibility and deployment observations
on the existing independently authenticated control-plane API.

Before enabling readback, the existing authorized operator must capture an actual
`GET d1/database/<inventory UUID>` response using existing OAuth access, verify
the returned UUID and name against the fixed account and inventory, and capture
the source Worker's actual deployment and `DB` binding. Retain this evidence in
the parent-owned protected bootstrap configuration, outside merchant inputs and
staff-writable operation records. Never hand OAuth credentials to the publisher.
The publisher cannot create, replace or edit this trust record.

On every resource assertion and ordinary metadata call, independently inspect the actual
source Worker through the live control plane. Check the fixed account/script,
active version, test environment, installation/merchant identities, private
visibility and exactly one `DB` D1 binding matching the independently verified
UUID. Reject duplicates, missing bindings and drift. Check again after readback
and require the response's `CF_VERSION_METADATA.id` to equal that same active
version. Read-only subject scans may share full identity checks at batch entry
and exit. Successive reads share a post-read/pre-read private-visibility sample,
with a fresh pre-check after an idle gap over one second and no boundary reuse
after failure. Each response still matches the opening version and scope, with no
deployment permitted before successful batch closure. Sampling does not promise
continuous detection of out-of-band changes. Trust only a reviewed retained predecessor or approved successor; a
Worker response cannot enroll a version or database.

The owner-approved identity change is explicit: the DB name is independently
observed at bootstrap, not observed live through
Worker bindings. Bindings expose UUID, not authoritative database name. If the
old guard's *fresh name lookup on every invocation* remains mandatory, the
minimum additional step is an authorized operator OAuth identity refresh for
that invocation. Without that step, describe the guarantee honestly as a pinned
bootstrap name plus freshly verified immutable UUID, not live name attestation.
No account-wide D1 token, name constant, SQL proxy or metadata exception closes
this distinction.

## Implemented Surface

The existing source Worker and its existing `DB` binding now provide a bounded
authenticated POST operation at `/internal/operator-readback`, using the existing protected post-purchase token
and existing authenticated service-binding transport. Public storefront routes
must continue rejecting this internal path. No new Worker, broker, queue,
database, secret or public gateway is required. Existing authorized operator
access must install and verify the endpoint before the limited publisher relies
on it; there is no safe self-bootstrap using the old Worker.
The handler also requires the existing non-root private-source API prefix;
supported public-source configurations have no such prefix and are rejected
before a query even with a valid token. Live control-plane private visibility
is independently enforced by the transport.

The explicit native method is used instead of overriding `api.query`:

```python
installation.read_operator_metadata("migration-ledger", {"namespace": "commerce"})
```

One shared operation-definition module supplies fixed statements to both the
normal native path and the source Worker. No request contains SQL, database ID,
store, environment, table name, key material or arbitrary filters. Worker scope
comes from its existing test-only merchant/installation bindings.

| Operation | Allowed arguments | Existing consumer / unchanged guard |
| --- | --- | --- |
| `migration-namespaces` | none | `check_schema`: exact namespace set |
| `migration-ledger` | one of commerce/subscriber/reviews/context | `check_schema`: exact ordered position/path/checksum rows and source comparison |
| `suppression-key-current` | none | `pin_suppression`: existing key version/check compared to the local vault-derived value |
| `post-purchase-fence` | none | `post_purchase_fence`: existing full status/classification/watermark guards |
| `review-subject` | bounded subject ID and canonical path | verifier: exact identity and case-insensitive path collision |
| `review-name` / `review-counter` | bounded subject ID | verifier: exact display-name and single-counter checks |

The three subject operations return distinct row sets; they do not collapse
them into an existence Boolean or join away duplicates. They preserve the verifier's
exact comparisons and nonzero counter values. Each operation is SELECT-only,
rejects unknown fields/operations, enforces a small body/response/time/row bound,
and fails rather than silently truncating. No customer email, review body,
secret, order payload or execution identity is returned.

Only these named read call sites switch transport. `assert_resources` retains the
independent bootstrap plus live-control-plane identity path above; it cannot be
replaced by the metadata endpoint. Default D1-backed behavior, source ledger
checks and all write paths remain unchanged. Migration, seed, snapshot import,
receipt exports and arbitrary operator requests are not remotely enabled by
this transport. The existing fence classifier should be shared without its
installer/import dependencies so Worker code cannot invoke initialization.

## Selecting The Transport

The parent-captured evidence uses schema
`ep.existing-uat-database-identity.v1`, including the actual database name/UUID,
source Worker/version/binding, account, inventory digest and observation time.
Its SHA-256 digest must come from protected executor configuration, not from a
staff request or a candidate artifact. Both the evidence file and the digest are
required; no automatic fallback to D1 REST occurs on a failed metadata read.
The parser rejects substituted, symlinked, writable or malformed evidence.

Programmatic construction retains all existing method APIs:

```python
installation = Installation(
    directory, credentials, api,
    operator_identity_evidence=protected_evidence_path,
    operator_identity_sha256=trusted_evidence_digest,
)
installation.deploy(verify_existing_review_subjects=True)
```

The CLI equivalents are global `--operator-identity-evidence FILE` and
`--operator-identity-sha256 HEX64`, followed by the supported command. Supported
commands are build, deploy, verify, doctor, pause and the two existing catalogue/
test-recipient reconfigurations. Deploy must also explicitly select
`--verify-existing-review-subjects`. Migration, subject seeding and customer/
delivery receipt exports fail closed in metadata-only mode. The `SOURCE`
service-binding transport permits only this fixed POST path.

The existing operator first installs a reviewed endpoint-capable source release
through the normal authorized build/deploy path without metadata flags, using
verify-existing mode. The limited publisher cannot bootstrap from an old source
version missing the endpoint. The endpoint reuses `CARTRAY_POST_PURCHASE_TOKEN`;
no separate token or environment-variable permission is introduced. Missing or
invalid existing authentication fails closed before a database read.

During a replacement deployment the already verified source predecessor is
retained explicitly while the new version map is incomplete. Only that exact
predecessor remains eligible until the source replacement is recorded. Before
publishing a replacement source, the native operator durably records its target
version as pending. A lost publish acknowledgment holds both deployment and
metadata reads for operator reconciliation, whether or not the target became
active. It never implicitly trusts an unknown version or repeats that publish.

## Qualification Before Any Hosted Use

Tests use actual SQLite migrations and fake API action/query recording to compare
direct and remote operation results and errors. Test wrong/missing/duplicate
UUID bindings, wrong bootstrap name/account/script, writable or substituted
trust evidence, stale or unexpected Worker version, before/after version drift,
wrong token/test scope, disabled endpoint, unknown operations/fields, SQL-shaped
input, row/size bounds, changed ledgers/suppression/fence, ambiguous subjects,
nonzero counters and failures before deployment effects. Verify no D1 REST call
or write occurs through the selected remote read path and that normal native
behavior remains unchanged. Qualify actual Worker execution locally as well as
the Python handler; fake API success is not hosted proof.

Metadata requires its own reviewed runtime change and qualified schema-15
maintenance successor. The verify-only backport
`5b0094c3b11aa9a1be11ff434ede97c295b28cac` contains no endpoint and must not be
presented as metadata-capable. Bootstrap endpoint installation and actual OAuth
identity evidence remain separate explicit operator actions; neither has run.
