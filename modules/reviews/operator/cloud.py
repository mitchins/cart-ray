"""Authenticated operator transport. Credentials never enter inventories or output."""

import json
import secrets
import urllib.error
import urllib.parse
import urllib.request

MAX_RESPONSE = 40 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        raise CloudError("provider redirect refused; credentials are not forwarded")


class CloudError(RuntimeError):
    """Safe public diagnostic with bounded provider evidence kept out of its text."""

    def __init__(self, message, *, provider_errors=()):
        super().__init__(message)
        self.provider_errors = tuple(
            {"code": item.get("code"), "message": item["message"][:4096]}
            for item in list(provider_errors)[:16]
            if isinstance(item, dict) and isinstance(item.get("message"), str)
        )


def provider_error_details(value):
    """Normalize bounded provider evidence for both HTTP and envelope failures."""
    errors = value.get("errors", []) if isinstance(value, dict) else []
    return errors if isinstance(errors, list) else []


def error_codes(value):
    """Extract bounded numeric provider codes without trusting response shapes."""
    return [item["code"] for item in provider_error_details(value)
            if isinstance(item, dict) and type(item.get("code")) is int]


class API:
    def __init__(self, account, token):
        self.account = account
        self.token = token

    def request(self, path, method="GET", data=None, raw=False, headers=None, envelope=False):
        request_headers = {"Authorization": "Bearer " + self.token, **(headers or {})}
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode()
            request_headers["Content-Type"] = "application/json"
        url = "https://api.cloudflare.com/client/v4/accounts/" + self.account + "/" + path
        request = urllib.request.Request(url, method=method, headers=request_headers, data=data)
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
                body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE:
                    raise CloudError("provider response exceeds operator bound")
                if raw:
                    return response.headers.get("Content-Type"), body
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read(65536))
                codes = error_codes(payload)
                details = provider_error_details(payload)
            except (ValueError, TypeError):
                codes, details = [], []
            remedy = (
                "; account resource limit: supply approved capacity then resume"
                if any(code in (7406, 10072) for code in codes)
                else ""
            )
            raise CloudError(f"Cloudflare {method} {path}: HTTP {error.code}, provider codes {codes}{remedy}",
                             provider_errors=details) from None
        except (urllib.error.URLError, TimeoutError):
            raise CloudError(f"Cloudflare {method} {path}: unavailable; retry the same command") from None
        try:
            result = json.loads(body)
        except ValueError:
            raise CloudError(f"Cloudflare {method} {path}: malformed provider response") from None
        if not isinstance(result, dict):
            raise CloudError(f"Cloudflare {method} {path}: malformed provider response")
        if result.get("success") is not True:
            codes = error_codes(result)
            raise CloudError(f"Cloudflare {method} {path}: provider codes {codes}",
                             provider_errors=provider_error_details(result))
        return result if envelope else result.get("result")

    def queue_listing(self):
        """Follow Queues page metadata rather than guessing its page size."""
        rows, prior = [], None
        for page in range(1, 101):
            value = self.request(f"queues?page={page}", envelope=True)
            if not isinstance(value, dict):
                raise CloudError("provider queue list has an unexpected shape")
            batch = value.get("result", value)
            if isinstance(batch, dict):
                batch = batch.get("queues", batch.get("items", []))
            if not isinstance(batch, list) or any(not isinstance(item, dict) for item in batch):
                raise CloudError("provider queue list has an unexpected shape")
            info = value.get("result_info", {})
            if not isinstance(info, dict):
                raise CloudError("provider queue pagination has an unexpected shape")
            total = info.get("total_pages")
            if total is not None and (type(total) is not int or not 0 <= total <= 100):
                raise CloudError("provider queue page count exceeds operator bound")
            # Older responses omit metadata. An ignored page parameter repeats
            # the same full result; valid pagination has disjoint queue identities.
            if total is None and batch == prior:
                return rows
            rows.extend(batch)
            if total is not None and page < total and not batch:
                raise CloudError("provider queue pagination has an empty intermediate page")
            if not batch or (total is not None and page >= total):
                return rows
            prior = batch
        raise CloudError("resource list exceeds operator bound")

    def listing(self, path):
        if path == "queues":
            return self.queue_listing()
        rows = []
        page_size = 10 if path.startswith("pages/") else 100
        unpaged = path == "workers/scripts"
        for page in range(1, 101):
            request_path = (
                path if unpaged else path + ("&" if "?" in path else "?") + f"page={page}&per_page={page_size}"
            )
            batch = self.request(request_path)
            if isinstance(batch, dict):
                batch = batch.get("queues", batch.get("items", []))
            if not isinstance(batch, list) or any(not isinstance(item, dict) for item in batch):
                raise CloudError("provider list has an unexpected shape")
            rows.extend(batch)
            if unpaged or len(batch) < page_size:
                return rows
        raise CloudError("resource list exceeds operator bound")

    def query_results(self, database, body):
        result = self.request(f"d1/database/{database}/query", "POST", body)
        if (not isinstance(result, list) or not result
                or any(not isinstance(row, dict) or row.get("success") is not True for row in result)):
            raise CloudError("D1 operator query did not succeed")
        rows = [row.get("results", []) for row in result]
        if any(not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch) for batch in rows):
            raise CloudError("D1 operator query returned malformed rows")
        return rows

    def batch(self, database, statements):
        """Keep generated statements in one explicit REST batch, without file chunking."""
        return self.query_results(database, {"batch": [{"sql": sql} for sql in statements]})

    def query(self, database, sql, params=()):
        return self.query_results(database, {"sql": sql, "params": list(params)})[0]

    def upload(self, name, modules, metadata, create=False):
        boundary = "----cartray-operator-" + secrets.token_hex(16)
        chunks = []
        for filename, content, kind in [("metadata", json.dumps(metadata).encode(), "application/json"), *modules]:
            disposition = f'form-data; name="{filename}"'
            if filename != "metadata":
                disposition += f'; filename="{filename}"'
            chunks.append(
                (f"--{boundary}\r\nContent-Disposition: {disposition}\r\nContent-Type: {kind}\r\n\r\n").encode()
                + content
                + b"\r\n"
            )
        body = b"".join(chunks) + f"--{boundary}--\r\n".encode()
        return self.request(
            f"workers/scripts/{name}" + ("" if create else "/versions"),
            "PUT" if create else "POST",
            body,
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        )

    def publish(self, name, version):
        return self.request(
            f"workers/scripts/{name}/deployments",
            "POST",
            {"strategy": "percentage", "versions": [{"version_id": version, "percentage": 100}]},
        )

    def version(self, name):
        deployments = self.request(f"workers/scripts/{name}/deployments")
        rows = deployments if isinstance(deployments, list) else deployments.get("deployments", [])
        if not rows:
            raise CloudError(f"{name}: no deployed version")
        current = max(rows, key=lambda item: item["created_on"])
        if len(current["versions"]) != 1 or current["versions"][0]["percentage"] != 100:
            raise CloudError(f"{name}: traffic split is incompatible with verified installation")
        return self.request(f"workers/scripts/{name}/versions/{current['versions'][0]['version_id']}")

    def source_version_content(self, name, version):
        """Read one immutable version; provider bytes are data, never executed."""
        from uuid import UUID

        if str(UUID(version)) != version:
            raise ValueError("a full immutable source version UUID is required")
        return self.request(f"workers/workers/{name}/versions/{version}?include=modules")


def stripe(key, path, form=None, idempotency=None):
    if not key.startswith(("sk_test_", "rk_test_")):
        raise CloudError("only a Stripe test key is accepted")
    headers = {"Authorization": "Bearer " + key, "Stripe-Version": "2025-09-30.clover"}
    if idempotency:
        headers["Idempotency-Key"] = idempotency
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            urllib.request.Request("https://api.stripe.com/v1/" + path, headers=headers, data=data), timeout=30
        ) as response:
            return json.load(response)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as error:
        status = getattr(error, "code", "unavailable")
        raise CloudError(f"Stripe test operation {path}: {status}; retry without changing the installation") from None
