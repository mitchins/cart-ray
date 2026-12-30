"""Read fixed native metadata through a private, independently identified Worker."""

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

from operator_https_readback import read_https, validate_origin

from cartray.operator_metadata import statement, validate_rows
from cartray.source_provenance import SourceProvenance

PATH = "/internal/operator-readback"
UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate metadata key")
        result[key] = value
    return result


def load_identity(path, expected_sha256):
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise ValueError("trusted operator identity digest is required")
    fd = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o022 or info.st_size > 65536):
            raise ValueError("operator identity evidence is not protected")
        raw = stream.read(65537)
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("operator identity evidence differs from trusted digest")
    value = json.loads(raw, object_pairs_hook=unique_keys)
    fields = {"schema", "account_id", "authority", "credentials_exported", "database", "db_binding",
              "inventory_sha256", "observed_at", "source_version", "source_worker"}
    if (not isinstance(value, dict) or set(value) != fields
            or value["schema"] != "ep.existing-uat-database-identity.v1"
            or value["authority"] != "existing-operator-oauth-read-only"
            or value["credentials_exported"] is not False
            or not isinstance(value["inventory_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", value["inventory_sha256"])
            or not isinstance(value["source_version"], str) or not UUID.fullmatch(value["source_version"])
            or not isinstance(value["observed_at"], str) or not value["observed_at"]):
        raise ValueError("invalid independent operator identity evidence")
    database = value["database"]
    binding = value["db_binding"]
    if (not isinstance(database, dict) or set(database) != {"name", "uuid"}
            or not isinstance(database["uuid"], str) or not UUID.fullmatch(database["uuid"])
            or not isinstance(binding, dict) or set(binding) - {"name", "type", "id", "database_id"}
            or binding.get("name") != "DB" or binding.get("type") != "d1"
            or binding.get("database_id") != database["uuid"]
            or ("id" in binding and binding["id"] != database["uuid"])):
        raise ValueError("independent database/binding identity differs")
    return value


class MetadataReadback:
    BOUNDARY_MAX_AGE = 1.0

    def __init__(self, installation, path, expected_sha256, source_context=None, readback_origin=None):
        self.installation = installation
        self.readback_origin = validate_origin(readback_origin) if readback_origin is not None else None
        self.identity = load_identity(path, expected_sha256)
        self.check_scope()
        self.source_provenance = SourceProvenance(installation.api, self.identity, source_context)
        self._batch_version = None
        self._batch_visibility_at = None

    @contextmanager
    def batch(self):
        """Validate one read-only observation group before its caller can proceed."""
        if self._batch_version is not None:
            raise ValueError("operator metadata read batches cannot be nested")
        version = self.live_identity()
        self._batch_version = version
        self._batch_visibility_at = monotonic()
        try:
            yield
        finally:
            self._batch_version = None
            self._batch_visibility_at = None
            if self.live_identity() != version:
                raise ValueError("operator readback source changed during observation")

    def check_scope(self):
        op, identity = self.installation, self.identity
        if (not op.api or getattr(op.api, "account", None) != op.config["account_id"]
                or identity["account_id"] != op.config["account_id"]
                or identity["source_worker"] != op.name("source")
                or identity["database"] != {"uuid": op.db("commerce"), "name": op.name("commerce")}
                or (self.readback_origin is not None and op.config.get('storefront_origin') != self.readback_origin)
                or op.config.get("source_mode", "public") != "private" or not op.has_post_purchase
                or not op.config["reviews_enabled"] or not op.consolidated):
            raise ValueError("operator readback requires the independently pinned private consolidated UAT scope")

    def live_identity(self):
        self.check_scope()
        op = self.installation
        deployment = op.state.get("deployment", {})
        if deployment.get("metadata_source_publish_pending"):
            raise ValueError("source publish outcome requires operator reconciliation before metadata readback")
        actual = op.api.version(op.name("source"))
        if not isinstance(actual, dict) or not isinstance(actual.get("id"), str) or not UUID.fullmatch(actual["id"]):
            raise ValueError("operator readback active source version is unavailable")
        self.source_provenance.verify(actual["id"])
        observed = {}
        for item in actual.get("resources", {}).get("bindings", []):
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] in observed:
                raise ValueError("operator readback bindings are invalid or ambiguous")
            observed[item["name"]] = item
        if (observed.get("DB", {}).get("type") != "d1"
                or observed["DB"].get("database_id") != self.identity["database"]["uuid"]
                or observed.get("CF_VERSION_METADATA", {}).get("type") != "version_metadata"
                or observed.get("CARTRAY_POST_PURCHASE_TOKEN", {}).get("type") != "secret_text"):
            raise ValueError("operator readback live database/version/auth binding differs")
        for name, expected in (("CARTRAY_ENVIRONMENT", "test"),
                               ("CARTRAY_INSTALLATION_ID", op.config["namespace"]),
                               ("CARTRAY_MERCHANT_ID", op.config["store_key"]),
                               ("CARTRAY_SOURCE_API_PATH", op.config["source_api_path"])):
            if observed.get(name, {}).get("type") != "plain_text" or observed[name].get("text") != expected:
                raise ValueError("operator readback live installation scope differs")
        self.private_visibility()
        return actual["id"]

    def private_visibility(self):
        if self.installation.worker_visibility_errors("source"):
            raise ValueError("operator readback source must remain private")

    def assert_resource(self, resource):
        if resource != {"id": self.identity["database"]["uuid"], "name": self.identity["database"]["name"]}:
            raise ValueError("operator readback resource differs from independent database identity")
        self.live_identity()

    def read(self, operation, arguments):
        op = self.installation
        statement(operation, arguments, merchant=op.config["store_key"], installation=op.config["namespace"])
        self.check_scope()
        version = self._batch_version if self._batch_version is not None else self.live_identity()
        payload = {"operation": operation, "arguments": arguments}
        token = op.vault()["post_purchase_token"]
        if self._batch_version is not None and (self._batch_visibility_at is None
                or not 0 <= monotonic() - self._batch_visibility_at <= self.BOUNDARY_MAX_AGE):
            self.private_visibility()
            self._batch_visibility_at = monotonic()
        if self._batch_version is not None:
            self._batch_visibility_at = None
        if self.readback_origin is None:
            result = op.private("SOURCE", PATH, payload, token)
        else:
            result = read_https(self.readback_origin, payload, token)
        if (not isinstance(result, dict)
                or set(result) != {"format", "operation", "rows", "version_id", "store_key", "installation_id"}
                or type(result["format"]) is not int or result["format"] != 1
                or result["operation"] != operation or result["version_id"] != version
                or result["store_key"] != op.config["store_key"]
                or result["installation_id"] != op.config["namespace"]):
            raise ValueError("operator metadata response identity differs")
        rows = validate_rows(result["rows"], operation)
        if self._batch_version is None:
            if self.live_identity() != version:
                raise ValueError("operator readback source changed during observation")
        else:
            self.private_visibility()
            # This completed check also brackets the next immediately successive read.
            self._batch_visibility_at = monotonic()
        return rows
