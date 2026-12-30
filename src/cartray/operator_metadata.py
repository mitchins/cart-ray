"""Fixed test-installation SELECT operations; never accept caller-supplied SQL."""

import json
import re

MAX_ROWS = 256
MAX_RESPONSE_BYTES = 131072
OPERATIONS = {
    "migration-namespaces", "migration-ledger", "suppression-current", "post-purchase-fence",
    "review-subject", "review-name", "review-counter",
}
COLUMNS = {
    "migration-namespaces": {"namespace"},
    "migration-ledger": {"position", "path", "checksum"},
    "suppression-current": {"key_version", "key_check"},
    "post-purchase-fence": {"installation_count", "installation_merchant", "installation_environment",
                            "checkpoint_count", "checkpoint_merchant", "checkpoint_environment",
                            "activation_watermark", "last_outbox_id", "current_outbox_id", "execution_count",
                            "foreign_execution_count"},
    "review-subject": {"store_key", "environment", "subject_id", "kind", "canonical_path"},
    "review-name": {"public_name"},
    "review-counter": {"version", "contribution_count", "rated_count", "rating_sum"},
}
FENCE_STATUS_SQL = """SELECT
 (SELECT COUNT(*) FROM post_purchase_installation) AS installation_count,
 (SELECT merchant_id FROM post_purchase_installation WHERE singleton=1) AS installation_merchant,
 (SELECT environment FROM post_purchase_installation WHERE singleton=1) AS installation_environment,
 (SELECT COUNT(*) FROM post_purchase_checkpoint) AS checkpoint_count,
 (SELECT merchant_id FROM post_purchase_checkpoint WHERE singleton=1) AS checkpoint_merchant,
 (SELECT environment FROM post_purchase_checkpoint WHERE singleton=1) AS checkpoint_environment,
 (SELECT activation_watermark FROM post_purchase_checkpoint WHERE singleton=1) AS activation_watermark,
 (SELECT last_outbox_id FROM post_purchase_checkpoint WHERE singleton=1) AS last_outbox_id,
 (SELECT COALESCE(MAX(id),0) FROM outbox) AS current_outbox_id,
 (SELECT COUNT(*) FROM post_purchase_executions) AS execution_count,
 (SELECT COUNT(*) FROM post_purchase_executions
  WHERE merchant_id IS NOT ?1 OR environment IS NOT 'test') AS foreign_execution_count"""


def classify_fence(status, merchant):
    if status["installation_count"] == status["checkpoint_count"] == status["execution_count"] == 0:
        return "uninitialised"
    if (status["installation_count"] == 1 and status["checkpoint_count"] == status["execution_count"] == 0
            and status["installation_merchant"] == merchant and status["installation_environment"] == "test"):
        return "uninitialised"
    if (status["installation_count"] == status["checkpoint_count"] == 1
            and status["foreign_execution_count"] == 0
            and status["installation_merchant"] == status["checkpoint_merchant"] == merchant
            and status["installation_environment"] == status["checkpoint_environment"] == "test"
            and type(status["activation_watermark"]) is int and type(status["last_outbox_id"]) is int
            and 0 <= status["activation_watermark"] <= status["last_outbox_id"] <= status["current_outbox_id"]):
        return "retained"
    raise ValueError("post-purchase installation scope/checkpoint mismatch; no repair or rewind permitted")


def statement(operation, arguments, *, merchant, installation):
    if not isinstance(operation, str) or operation not in OPERATIONS or not isinstance(arguments, dict):
        raise ValueError("unknown metadata operation")
    fields = ({"namespace"} if operation == "migration-ledger" else
              {"subject_id", "canonical_path"} if operation == "review-subject" else
              {"subject_id"} if operation in ("review-name", "review-counter") else set())
    if set(arguments) != fields:
        raise ValueError("invalid metadata arguments")
    if "subject_id" in arguments:
        value = arguments["subject_id"]
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
            raise ValueError("invalid metadata subject")
    if "canonical_path" in arguments:
        value = arguments["canonical_path"]
        if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or not value.startswith("/")
                or any(ord(char) < 32 for char in value)):
            raise ValueError("invalid metadata path")
    scope = [merchant, "test"]
    if operation == "migration-namespaces":
        sql, params = "SELECT DISTINCT namespace FROM cartray_operator_migrations", []
    elif operation == "migration-ledger":
        namespace = arguments["namespace"]
        if namespace not in ("commerce", "subscriber", "reviews", "context"):
            raise ValueError("invalid metadata namespace")
        sql, params = ("SELECT position,path,checksum FROM cartray_operator_migrations "
                       "WHERE namespace=? ORDER BY position"), [namespace]
    elif operation == "suppression-current":
        sql, params = ("SELECT c.key_version,r.key_check FROM "
                       "review_suppression_key_current c JOIN review_suppression_key_registry r "
                       "USING(store_key,environment,installation_id,key_version) "
                       "WHERE c.store_key=? AND c.environment=? AND c.installation_id=?"), [*scope, installation]
    elif operation == "post-purchase-fence":
        sql, params = FENCE_STATUS_SQL, [merchant]
    elif operation == "review-subject":
        sql, params = ("SELECT store_key,environment,subject_id,kind,canonical_path FROM review_subjects "
                       "WHERE store_key=? AND environment=? AND (subject_id=? OR lower(canonical_path)=?)"), [
                           *scope, arguments["subject_id"], arguments["canonical_path"].casefold()]
    elif operation == "review-name":
        sql, params = ("SELECT public_name FROM review_subject_display_names "
                       "WHERE store_key=? AND environment=? AND subject_id=?"), [*scope, arguments["subject_id"]]
    else:
        sql, params = ("SELECT version,contribution_count,rated_count,rating_sum FROM native_publication_versions "
                       "WHERE store_key=? AND environment=? AND subject_id=?"), [*scope, arguments["subject_id"]]
    return sql + " LIMIT 257", params


def validate_rows(rows, operation):
    if (not isinstance(rows, list) or len(rows) > MAX_ROWS or any(not isinstance(row, dict) for row in rows)
            or len(json.dumps(rows).encode()) > MAX_RESPONSE_BYTES):
        raise ValueError("metadata response exceeds bounds or has invalid rows")
    if any(set(row) != COLUMNS[operation] or any(type(value) not in (str, int, type(None))
                                               for value in row.values()) for row in rows):
        raise ValueError("metadata response columns or values differ")
    if operation == "review-counter" and any(type(value) is not int for row in rows for value in row.values()):
        raise ValueError("metadata counter values are invalid")
    return rows


async def read_metadata(db, operation, arguments, *, merchant, installation):
    sql, params = statement(operation, arguments, merchant=merchant, installation=installation)
    result = await db.prepare(sql).bind(*params).all()
    if getattr(result, "success", True) is not True:
        raise ValueError("metadata query failed")
    return validate_rows([row.to_py() if hasattr(row, "to_py") else dict(row) for row in result.results], operation)
