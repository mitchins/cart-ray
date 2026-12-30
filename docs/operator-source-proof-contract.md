# Operator Source Proof Contract V1

Source implementation contract. Bootstrap/host execution remains HOLD.

## Producer

Run the fixed script with `/usr/bin/python3` and pinned native `src` on PYTHONPATH,
inside the existing credential-free UID65534 renderer sandbox, not as root:

```text
scripts/build_operator_source_proof.py
  --native-root FIXED_READ_ONLY_NATIVE_GIT
  --profile PROTECTED_PROFILE_JSON
  --profile-sha256 ROOT_CONFIGURATION_SHA256
  --context SEALED_CONTEXT_JSON
  --predecessor-merchant-input SEALED_CURRENT_PACKAGE/commerce
  --merchant-input SEALED_DERIVED_PACKAGE/commerce
  --preflight-lock SEALED_LOCK_JSON
  --locked-wheelhouse READ_ONLY_LOCKED_WHEELS
  --output /work/native-proof
```

Output must not exist. The script reuses the actual isolated Acorn builder twice,
with no remote API or attestation call. It requires schema15, exact native Git
HEAD, clean tracked source, exact full-package fingerprints and lock digest.
The selected lock must be the canonical, unlinked `preflight-lock.json` beside
the protected profile (the existing renderer uses `/inputs`); reads are bounded
to 128 KiB. Traversal, alternate siblings and links fail before the builder runs.
Dependencies: Node24.20.0, uv, native locked Wrangler4.127.1/esbuild0.28.1,
offline uv/npm caches copied to private scratch, and wheelhouse files named
`<uv.lock-wheel-sha256>.whl`. No `UV_PROJECT_ENVIRONMENT`, inherited virtualenv,
credentials or provider-fetched executable code. Both builds force offline mode.

This producer is the EP131 summary-only correction path, not a general commercial
catalogue migration mechanism. Both packages must compile against the SAME
independently approved raw lock, catalogue version and lookup-key set. Commercial
changes needing a different lock/version/key set deliberately fail the existing
compiler's preflight checks. They require a separately qualified release workflow;
this path does not introduce a second lock or relax the compiler.

Profile exact keys:

```json
{
  "schema": "cartray.operator-proof-profile.v1",
  "account_id": "32-hex",
  "source_worker": "fixed-source-worker",
  "database_uuid": "uuid",
  "bootstrap_source_version": "independently-captured-uuid",
  "required_secret_bindings": ["NAMES_ONLY"],
  "wrangler_config": "approved non-secret source TOML, OFF mode"
}
```

Context exact keys, all bound by the existing root helper to immutable accepted
claim, protected native pin and independently sealed current/derived packages:

```text
operation_id request_sha256 claim_id native_source predecessor_source_version
predecessor_merchant_inputs_sha256 merchant_inputs_sha256 catalogue_lock_sha256
```

`native_source` is the actual full40-hex source pin; hashes are hex64. IDs are
canonical UUIDs. Merchant hashes cover FULL packages, not only commerce. The
predecessor UUID/hash must agree with the immutable accepted predecessor.

## Result And Root Promotion

Only `/work/native-proof/operator-source-proof.json` is promoted. Exact top keys:

```text
schema = cartray.operator-source-proof.v1
operation_id request_sha256 claim_id native_source predecessor_source_version
predecessor_merchant_inputs_sha256 merchant_inputs_sha256 catalogue_lock_sha256
profile_sha256 account_id source_worker database_uuid bootstrap_source_version
main_module compatibility_date compatibility_flags expectations
```

`main_module` is `worker.py`. `expectations` has exactly `predecessor` and
`successor`. Each has exact keys `merchant_inputs_sha256`,
`commerce_input_sha256`, `modules`, `settings_sha256`. Modules are a name-sorted
list of exact `{name, content_type, sha256}` records, covering ALL uploaded
modules. Content types use the existing native artifact rule: `.py` is
`text/x-python`, `.mjs` is `application/javascript+module`, other files are
`application/octet-stream`. No module bytes or readable profile are exported.

`settings_sha256` has exactly `disabled` and `test`. The shared native
normalizer hashes canonical UTF-8 JSON (`sort_keys=True`, separators `(',',':')`)
over `{main_module, compatibility_date, compatibility_flags, bindings, usage_model}`. Flags
and normalized bindings are sorted, duplicates/unsupported semantic fields
rejected. Secret bindings include NAMES/types only; no secret contents. The
only OFF/TEST difference is `CARTRAY_POST_PURCHASE_MODE`.
Provider response fields are closed: only represented settings, module content,
explicit observational version metadata and empty unsupported execution fields
are accepted. Nonempty limits, placement, cache settings, exports, containers,
dependency metadata or other unsupported semantics fail closed;
unknown fields fail even if false/empty. The provider's derived `env` alias is
accepted only as a non-null object matching the raw `bindings` entries without
names, compared using canonical JSON so booleans, integers and floats cannot
alias one another. An absent `env` is supported; an explicit null is rejected.
No provider-selected execution limit is silently treated as an approved default.
The independently observed existing UAT API response reports `usage_model` as
`standard`. This is represented explicitly in every producer/consumer settings
digest; an omitted field normalizes to the documented standard default. Only
`standard` is supported: other model strings, null, empty or malformed values
are rejected. Proofs must be regenerated for this normalized settings shape;
old settings hashes do not authorize a newly verified successor.

Provider contract references: [version readback](https://developers.cloudflare.com/api/workers/versions/methods/get/)
and [documented usage-model default](https://developers.cloudflare.com/api/workers/legacy/scripts/usage-model/methods/update/).

The existing root renderer validates all context/profile/native pins and the
actual sealed package fingerprints, bounds/schema, then exclusively and
idempotently retains this JSON at:

```text
/opt/scs-ep-uat-release/native-proofs/<operation_id>.json
```

File root-owned0444, nlink1; ALL ancestors root-owned, nonwritable by987 and not
symlinks. The release account cannot create, replace or enroll this authority.
This is NOT a signer, new service or a release-owned build checksum.

## Native Consumer

`Installation(..., operator_identity_evidence=..., operator_identity_sha256=...,
operator_source_context=...)` accepts an independently supplied context with
exact keys: all context keys above plus `profile_sha256`. It constructs only the
fixed UUID proof path and verifies root ownership, every ancestor, nlink/modes,
strict schema and exact context/scope against the protected bootstrap proof.

Initial live authority is the protected `source_version`, never inventory. The
accepted predecessor UUID is independently trusted only through the root proof.
Other source versions require authenticated immutable provider modules/settings
matching either approved expectation (or an OFF/TEST-only clone of the immutable
anchored predecessor). Actual bindings and active version are checked before
and after every metadata read. Candidate source versions are verified before
publish. Replacement deployment requires the exact successor expectation, not
merely metadata-read eligibility or an approved predecessor clone. Explicit
OFF/TEST mode checks apply even to anchored UUIDs and cached results. Unknown
code/config never gains trust by matching mutable inventory.

Existing OFF lost-ACK transition recovery may observe a proven OFF target already
live and complete without republishing it. Unknown outcomes remain fail-closed;
no journal deletion or blind retry is a recovery protocol. After confirmed native/
frontend readback and baseline advancement, the existing protected predecessor
advances normally. No permanent version pin is introduced.
