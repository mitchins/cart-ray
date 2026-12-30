# Optional Operator HTTPS Readback

Operator-only transport selection; no Source Worker change or second bootstrap.
The existing deployed Source endpoint remains the authority for the same seven
named SELECT operations. The EP gateway/route and host deployment have separate
owners. This source change does not deploy or enable that route.

## Caller Contract

```python
installation = Installation(
    directory,
    credentials,
    operator_identity_evidence=protected_identity_path,
    operator_identity_sha256=independently_trusted_digest,
    operator_source_context=existing_operation_context,
    operator_readback_origin="https://epcore.effectivepolicy.com.au",
)
```

`operator_readback_origin` is a new optional keyword-only parameter, default
`None`. The caller must obtain it independently from trusted operator code/root
configuration, NOT browser input, environment, inventory or a request payload.
It is not persisted, and there is no CLI/config/environment switch for it.
The executor should check the explicit keyword exists before opening credential
descriptors; an older class accepting only arbitrary kwargs is not support.

The pin must be a canonical bare lowercase HTTPS origin with no userinfo, port,
path, query, fragment, whitespace/control characters or alternate spelling. It
must equal the independently validated installation `config.storefront_origin`.
The same comparison runs before every request and at both full identity checks;
the destination is always built from the trusted argument, never inventory.
Both independent identity evidence and its trusted digest are mandatory. Existing
source-context fields, proof semantics, DB scope and live provenance stay intact.

## Fixed Wire Protocol

- POST exactly `<pinned-origin>/api/commerce/operator-readback`.
- JSON body exactly `{"operation": existing_name, "arguments": existing_arguments}`.
- Authorization is Bearer plus the existing protected `post_purchase_token`.
  No new secret, token scope, frontend credential or browser-origin header.
- Fixed descriptive `User-Agent: CartRay-Operator/1.0`; no caller/environment
  override and no gateway/WAF policy change.
- UTF-8 JSON request at most 4096 bytes; Bearer value 32-512 printable non-space
  ASCII characters, consistent with the EP gateway and existing token.
- Default verified HTTPS/TLS, redirects refused by the existing `NoRedirect`
  handler, ambient proxies disabled, 15-second socket timeout, no retries.
- Accept status200, exact response URL, JSON content type, no compression and
  `Cache-Control: no-store`. Response at most131072 bytes; duplicate/invalid
  length/type/encoding/cache headers, malformed UTF-8/JSON, duplicate JSON keys,
  non-JSON numbers, oversized/truncated responses and HTTP/network errors reject.
  Diagnostics never include the response body or token.
- Existing format/operation/rows/version/store/installation validation remains
  unchanged. Ordinary reads check Source provenance, DB/auth bindings and private
  visibility before AND after the request. Subject scans check full live identity
  at both batch boundaries. A successful post-read private-visibility sample is
  also the pre-boundary for the next successive read, avoiding duplicate queries.
  The opening full check covers the first read. An idle gap over one second (or
  an invalid clock interval) requires a fresh pre-check. Failed reads cannot
  leave a reusable boundary. Ordinary reads retain their separate before/after checks.
  Every response must match the opening immutable version and fixed scope; no
  deployment may proceed until the closing full check succeeds. These are sampled
  checks, not continuous attestation of out-of-band changes. SQL and unknown scope arguments fail
  existing validation; the Source still authenticates and enforces all seven ops.

Selecting HTTPS never invokes Wrangler/private bindings and never falls back to
them or D1 REST on any error. `None` retains the existing private-binding behavior
for other users; it does not silently choose HTTPS after a preview-token failure.
Wrong auth, redirects, unavailable route, live drift or permission errors are
stops, not reasons for broader permissions, OAuth delegation or another gateway.

Qualified9a bootstrap and TEST restoration remain valid. Installing this operator
adapter is not a second native bootstrap or authorization to alter runtime modes,
subjects/counters, schema15, merchant inputs, frontend assets or existing policy.
Parent must qualify the actual opt-in HTTPS route with the existing credential
after source/route acceptance; local adapter tests are not a hosted success claim.
