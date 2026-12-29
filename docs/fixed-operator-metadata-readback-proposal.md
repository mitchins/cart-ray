# Fixed UAT Operator Readback Proposal

Source proposal only, based on merged main
`953c8f18bcc20836961020e9fefe6e91c4df6f06`. No endpoint is implemented or
installed by this document. No credential, migration, activation or provider
operation is authorized by this proposal.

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

On every resource assertion and metadata call, independently inspect the actual
source Worker through the live control plane. Check the fixed account/script,
active version, test environment, installation/merchant identities, private
visibility and exactly one `DB` D1 binding matching the independently verified
UUID. Reject duplicates, missing bindings and drift. Check again after readback
and require the response's `CF_VERSION_METADATA.id` to equal that same active
version. Trust only a reviewed retained predecessor or approved successor; a
Worker response cannot enroll a version or database.

The DB name is independently observed at bootstrap, not observed live through
Worker bindings. Bindings expose UUID, not authoritative database name. If the
old guard's *fresh name lookup on every invocation* remains mandatory, the
minimum additional step is an authorized operator OAuth identity refresh for
that invocation. Without that step, describe the guarantee honestly as a pinned
bootstrap name plus freshly verified immutable UUID, not live name attestation.
No account-wide D1 token, name constant, SQL proxy or metadata exception closes
this distinction.

## Minimal Code Surface

Use the existing source Worker and its existing `DB` binding. Add a bounded,
default-disabled private POST operation, for example
`/internal/operator-readback`, using the existing protected post-purchase token
and existing authenticated service-binding transport. Public storefront routes
must continue rejecting this internal path. No new Worker, broker, queue,
database, secret or public gateway is required. Existing authorized operator
access must install and verify the endpoint before the limited publisher relies
on it; there is no safe self-bootstrap using the old Worker.

Add an explicit native method rather than overriding `api.query`:

```python
def read_operator_metadata(self, operation, arguments=None):
    # Default: execute this operation's fixed SELECT locally through the D1 API.
    # Opt-in: verify bootstrap/live binding authority, call the existing Worker,
    # validate the typed bounded result and recheck its active version.
    ...
```

One shared operation-definition module can supply fixed statements to both the
normal native path and the source Worker. No request contains SQL, database ID,
store, environment, table name, key material or arbitrary filters. Worker scope
comes from its existing test-only merchant/installation bindings.

| Operation | Allowed arguments | Existing consumer / unchanged guard |
| --- | --- | --- |
| `migration-namespaces` | none | `check_schema`: exact namespace set |
| `migration-ledger` | one of commerce/subscriber/reviews/context | `check_schema`: exact ordered position/path/checksum rows and source comparison |
| `suppression-key-current` | none | `pin_suppression`: existing key version/check compared to the local vault-derived value |
| `post-purchase-fence` | none | `post_purchase_fence`: existing full status/classification/watermark guards |
| `review-subject` | bounded subject ID and canonical path | verifier: exact identity, case-insensitive path collision, display-name and single-counter checks |

The `review-subject` result contains three distinct row sets; do not collapse
them into an existence Boolean or join away duplicates. Preserve the verifier's
exact comparisons and nonzero counter values. Each operation is SELECT-only,
rejects unknown fields/operations, enforces a small body/response/time/row bound,
and fails rather than silently truncating. No customer email, review body,
secret, order payload or execution identity is returned.

Switch only these named read call sites. `assert_resources` must retain the
independent bootstrap plus live-control-plane identity path above; it cannot be
replaced by the metadata endpoint. Default D1-backed behavior, source ledger
checks and all write paths remain unchanged. Migration, seed, snapshot import,
receipt exports and arbitrary operator requests are not remotely enabled by
this transport. The existing fence classifier should be shared without its
installer/import dependencies so Worker code cannot invoke initialization.

## Qualification Before Any Hosted Use

Use actual SQLite migrations and fake API action/query recording to compare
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
