"""Fenced submission evidence shared by SQLite and D1.

An unknown submission never becomes safe merely because its owner disappeared.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from .errors import CheckoutInProgress, SettlementInconsistency


def customer_request(order_id, admission):
    from .checkout_email_policy import validate_admission
    validate_admission(admission)
    return json.dumps({"idempotency_key": f"cartray-customer-v1:{order_id}",
                       "form": {"email": json.loads(admission)["email"]}}, sort_keys=True, separators=(",", ":"))


def _encode_attempt(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return encoded, sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class PreparedAttempt:
    attempt_id: str
    spec_json: str
    spec_digest: str
    binding_nonce: str

    @classmethod
    def prepare(cls, spec: dict) -> PreparedAttempt:
        attempt_id, nonce = uuid4().hex, uuid4().hex
        spec = json.loads(json.dumps(spec))
        # Default-off attempts must remain decodable after a pre-name-policy rollback.
        if spec["spec"].get("checkout_name_required") is False:
            del spec["spec"]["checkout_name_required"]
        spec["spec"]["idempotency_key"] = f"cartray-checkout-v2:{attempt_id}"
        spec["form"] = {**spec["form"], "client_reference_id": attempt_id,
                        "metadata[cartray_attempt_nonce]": nonce}
        encoded, digest = _encode_attempt(spec)
        return cls(attempt_id, encoded, digest, nonce)

    def validate_order(self, order, projection_nonce):
        from .canonical import CanonicalItem, projection_metadata
        from .models import CheckoutSpec
        from .stripe import _checkout_session_form
        value = json.loads(self.spec_json)
        canonical, digest = _encode_attempt(value)
        if canonical != self.spec_json or digest != self.spec_digest:
            raise ValueError("invalid preparation digest")
        raw_spec = value["spec"]
        raw_spec["line_items"] = tuple(tuple(line) for line in raw_spec["line_items"])
        spec = CheckoutSpec(**raw_spec)
        expected_metadata = projection_metadata(order_id=order.order_id, catalogue_version=order.manifest_version,
            items=tuple(CanonicalItem(item.product_key, item.quantity) for item in order.items), nonce=projection_nonce)
        expected_facts = {"currency": order.currency, "lines": [
            [item.stripe_price_id, item.quantity, item.unit_amount_minor, order.currency] for item in order.items]}
        expected_form = {**_checkout_session_form(spec), "client_reference_id": self.attempt_id,
                         "metadata[cartray_attempt_nonce]": self.binding_nonce}
        if (value.get("environment") != "test" or spec.order_id != order.order_id
                or spec.idempotency_key != f"cartray-checkout-v2:{self.attempt_id}"
                or spec.metadata != expected_metadata or expected_metadata["cr_items_digest"] != order.items_digest
                or json.dumps(value.get("order_facts"), sort_keys=True) != json.dumps(expected_facts, sort_keys=True)
                or any(type(quantity) is not int for _, quantity in spec.line_items)
                or spec.line_items != tuple((item.stripe_price_id, item.quantity) for item in order.items)
                or spec.invoice_creation_enabled != order.invoice_creation_enabled
                or spec.email_admission_json != order.email_admission_json
                or spec.checkout_name_required != order.checkout_name_required
                or (order.email_admission_json is not None and spec.customer_id is None)
                or spec.invoice_policy_json != order.invoice_policy_json or value.get("form") != expected_form):
            raise ValueError("preparation does not match immutable order")

    def insertion(self, order_id: str, now: int) -> tuple[str, tuple]:
        return (
            """INSERT INTO checkout_creation_attempts
               (attempt_id,order_id,attempt_no,phase,spec_json,spec_digest,idempotency_key,
                environment,binding_nonce,created_at,updated_at)
               VALUES (?,?,1,'prepared',?,?,?,?,?,?,?)""",
            (self.attempt_id, order_id, self.spec_json, self.spec_digest,
             f"cartray-checkout-v2:{self.attempt_id}", json.loads(self.spec_json)["environment"],
             self.binding_nonce, now, now),
        )


class AttemptLedger:
    def __init__(self, store, *, clock=None):
        self.store = store
        self.clock = clock

    def _fence_time(self, now):
        return max(now, int(self.clock())) if self.clock is not None else now

    async def customer_preparation(self, order):
        row = await self._read("SELECT * FROM checkout_customer_preparations WHERE order_id=?", order.order_id)
        if row is None or row["request_json"] != customer_request(order.order_id, order.email_admission_json):
            raise SettlementInconsistency("no matching positive Customer preparation")
        return row

    async def customer_binding(self, order_id):
        row = await self._read("SELECT customer_id FROM checkout_customer_bindings WHERE order_id=?", order_id)
        return row["customer_id"] if row else None

    async def bind_customer(self, order, customer_id):
        await self.customer_preparation(order)
        await self._write("INSERT OR IGNORE INTO checkout_customer_bindings(order_id,customer_id) VALUES (?,?)",
                          order.order_id, customer_id)
        if await self.customer_binding(order.order_id) != customer_id:
            raise SettlementInconsistency("checkout Customer changed")

    async def prepare_customer_session(self, order, prepared, *, now):
        marker = await self.customer_preparation(order)
        shell = await self._read("SELECT * FROM checkout_sessions WHERE order_id=?", order.order_id)
        prepared.validate_order(order, shell["projection_nonce"])
        spec = json.loads(prepared.spec_json)["spec"]
        if spec["customer_id"] != await self.customer_binding(order.order_id):
            raise SettlementInconsistency("prepared Customer binding mismatch")
        sql, args = prepared.insertion(order.order_id, now)
        sql = sql.replace("VALUES (", "SELECT ").rstrip().removesuffix(")")
        sql += """ WHERE EXISTS (SELECT 1 FROM checkout_customer_preparations WHERE order_id=? AND request_json=?)
            AND EXISTS (SELECT 1 FROM checkout_customer_bindings WHERE order_id=? AND customer_id=?)
            AND EXISTS (SELECT 1 FROM checkout_sessions WHERE order_id=? AND state='creating'
                AND external_session_id IS NULL AND redirect_url IS NULL AND projection_nonce=?)
            AND NOT EXISTS (SELECT 1 FROM checkout_creation_attempts WHERE order_id=?)"""
        try:
            await self._write(sql, *args, order.order_id, marker["request_json"], order.order_id, spec["customer_id"],
                              order.order_id, shell["projection_nonce"], order.order_id)
        except Exception:
            if await self.load(order.order_id) is None:
                raise
        winner = await self.load(order.order_id)
        if winner is None:
            raise SettlementInconsistency("Session preparation was not persisted")
        return winner

    async def _read(self, sql, *args):
        if hasattr(self.store, "connection"):
            row = self.store.connection.execute(sql, args).fetchone()
            return dict(row) if row is not None else None
        return await self.store._first(sql, *args)

    async def _write(self, sql, *args):
        if hasattr(self.store, "connection"):
            with self.store.connection:
                return self.store.connection.execute(sql, args).rowcount
        result = await self.store.database.prepare(sql).bind(*args).run()
        from .store import _changes
        return _changes(result)

    async def load(self, order_id):
        return await self._read(
            "SELECT * FROM checkout_creation_attempts WHERE order_id=? ORDER BY attempt_no DESC LIMIT 1",
            order_id,
        )

    async def _persisted(self, row):
        current = await self._read("SELECT * FROM checkout_creation_attempts WHERE attempt_id=?", row["attempt_id"])
        keys = ("attempt_id", "order_id", "spec_digest", "spec_json", "binding_nonce", "idempotency_key",
                "environment")
        if current is None or any(current[key] != row[key] for key in keys):
            raise SettlementInconsistency("attempt evidence mismatch")
        if current["environment"] != "test":
            raise SettlementInconsistency("attempt recovery is TEST only")
        if sha256(current["spec_json"].encode()).hexdigest() != current["spec_digest"]:
            raise SettlementInconsistency("attempt digest mismatch")
        if row.get("session_id") is not None and any(current[key] != row[key] for key in (
                "session_id", "payment_intent_id", "response_pi_state")):
            raise SettlementInconsistency("attempt provider evidence mismatch")
        return current

    async def _owned_reload(self, row, *, token, generation, phase, now):
        current = await self._persisted(row)
        now = self._fence_time(now)
        if (current["owner_token"] != token or current["owner_generation"] != generation
                or current["phase"] != phase or current["lease_until"] is None or current["lease_until"] <= now):
            raise CheckoutInProgress("attempt ownership changed during reload")
        return current

    async def release(self, row, *, now):
        await self._persisted(row)
        now = self._fence_time(now)
        changed = await self._write(
            """UPDATE checkout_creation_attempts SET owner_token=NULL,lease_until=NULL,updated_at=?
               WHERE attempt_id=? AND owner_token=? AND owner_generation=? AND lease_until>?""",
            now, row["attempt_id"], row["owner_token"], row["owner_generation"], now,
        )
        if changed != 1:
            raise CheckoutInProgress("attempt release lost ownership")

    async def issue(self, row, url, *, now):
        await self._persisted(row)
        now = self._fence_time(now)
        changed = await self._write(
            """UPDATE checkout_creation_attempts SET phase='issued',session_url=?,updated_at=?
               WHERE attempt_id=? AND phase='sealed' AND owner_token=?
               AND owner_generation=? AND lease_until>? AND spec_digest=?
               AND EXISTS (SELECT 1 FROM checkout_sessions s WHERE s.order_id=checkout_creation_attempts.order_id
                   AND s.state='redirect_issued' AND s.external_session_id=checkout_creation_attempts.session_id
                   AND s.redirect_url=?)""",
            url, now, row["attempt_id"], row["owner_token"], row["owner_generation"], now, row["spec_digest"], url,
        )
        if changed != 1:
            current = await self._persisted(row)
            attached = await self._read("SELECT * FROM checkout_sessions WHERE order_id=?", row["order_id"])
            if (current["phase"] == "issued" and current["session_url"] == url and attached is not None
                    and attached["state"] == "redirect_issued" and attached["redirect_url"] == url
                    and attached["external_session_id"] == current["session_id"]):
                return
            raise CheckoutInProgress("attempt issuance lacks matching persisted attachment or ownership")

    async def repair_issued(self, row, *, now):
        await self._persisted(row)
        # A committed redirect is positive evidence, not lease takeover. Repair
        # only from its exact persisted binding/URL and never emit another event.
        changed = await self._write(
            """UPDATE checkout_creation_attempts SET phase='issued',updated_at=?,owner_token=NULL,lease_until=NULL,
               session_url=(SELECT s.redirect_url FROM checkout_sessions s
                   WHERE s.order_id=checkout_creation_attempts.order_id)
               WHERE attempt_id=? AND spec_digest=? AND phase='sealed'
               AND EXISTS (SELECT 1 FROM checkout_sessions s WHERE s.order_id=checkout_creation_attempts.order_id
                   AND s.state='redirect_issued' AND s.external_session_id=checkout_creation_attempts.session_id
                   AND s.redirect_url IS NOT NULL)""", now, row["attempt_id"], row["spec_digest"],
        )
        return changed == 1

    async def claim(self, row, *, now: int, lease_seconds: int = 60):
        if lease_seconds < 1:
            raise ValueError("attempt lease must be positive")
        token = uuid4().hex
        await self._persisted(row)
        now = self._fence_time(now)
        changed = await self._write(
            """UPDATE checkout_creation_attempts SET owner_token=?,owner_generation=owner_generation+1,
               lease_until=?,updated_at=? WHERE attempt_id=? AND phase=? AND owner_generation=?
               AND phase IN ('prepared','session_known','sealed')
               AND (lease_until IS NULL OR lease_until<=?)""",
            token, now + lease_seconds, now, row["attempt_id"], row["phase"], row["owner_generation"], now,
        )
        if changed != 1:
            raise CheckoutInProgress("attempt ownership unavailable")
        return await self._owned_reload(row, token=token, generation=row["owner_generation"] + 1,
                                        phase=row["phase"], now=now)

    async def transition(self, row, phase, *, now: int, negative_reason=None):
        allowed = {("prepared", "submission_unknown"), ("prepared", "not_submitted"),
                   ("session_known", "sealed")}
        if (row["phase"], phase) not in allowed:
            raise ValueError("invalid owner transition")
        await self._persisted(row)
        now = self._fence_time(now)
        changed = await self._write(
            """UPDATE checkout_creation_attempts SET phase=?,updated_at=?,negative_reason=?,
               submitted_at=CASE WHEN ?='submission_unknown' THEN ? ELSE submitted_at END
               WHERE attempt_id=? AND phase=? AND owner_token=? AND owner_generation=? AND lease_until>?""",
            phase, now, negative_reason, phase, now, row["attempt_id"], row["phase"],
            row["owner_token"], row["owner_generation"], now,
        )
        if changed != 1:
            raise CheckoutInProgress("attempt ownership lost")
        return await self._owned_reload(row, token=row["owner_token"], generation=row["owner_generation"],
                                        phase=phase, now=now)

    async def checkpoint(self, row, *, session_id: str, payment_intent_id=None,
                         response_pi_state="absent", now: int):
        # Only trusted gateway response callbacks may invoke this method. No lease
        # is needed for late positive evidence from the original submission.
        await self._persisted(row)
        try:
            changed = await self._write(
                """UPDATE checkout_creation_attempts SET phase='session_known',session_id=?,
                   payment_intent_id=?,response_pi_state=?,updated_at=?,owner_token=NULL,lease_until=NULL
                   WHERE attempt_id=? AND spec_digest=? AND phase='submission_unknown' AND session_id IS NULL""",
                session_id, payment_intent_id, response_pi_state, now, row["attempt_id"], row["spec_digest"],
            )
        except Exception as error:
            bound = await self._read("SELECT order_id FROM checkout_creation_attempts WHERE session_id=?", session_id)
            if bound is not None and bound["order_id"] != row["order_id"]:
                raise SettlementInconsistency("provider session belongs to another order") from error
            # An ambiguous acknowledgement can be resolved positively only by
            # the exact committed checkpoint, never by inferring non-submission.
            committed = await self._persisted(row)
            if (committed["session_id"] != session_id or committed["payment_intent_id"] != payment_intent_id
                    or committed["response_pi_state"] != response_pi_state):
                raise
            changed = 0
        current = await self._persisted(row)
        if changed != 1 and (current is None or current["session_id"] != session_id
                            or current["payment_intent_id"] != payment_intent_id
                            or current["response_pi_state"] != response_pi_state):
            raise SettlementInconsistency("conflicting provider checkpoint")
        await self.mirror(current, now=now)
        return {**current, "owner_token": None, "lease_until": None}

    async def mirror(self, row, *, now: int):
        current = await self._persisted(row)
        if current["phase"] not in {"session_known", "sealed", "issued"}:
            raise ValueError("no provider evidence to mirror")
        if row.get("session_id") != current["session_id"]:
            raise SettlementInconsistency("mirror session evidence mismatch")
        row = current
        await self._write(
            """UPDATE checkout_sessions SET external_session_id=?,state='session_created',updated_at=?
               WHERE order_id=? AND external_session_id IS NULL AND redirect_url IS NULL
               AND state='creating' AND settlement_state='pending'
               AND EXISTS (SELECT 1 FROM checkout_creation_attempts a WHERE a.attempt_id=?
                   AND a.order_id=checkout_sessions.order_id AND a.session_id=?
                   AND a.phase IN ('session_known','sealed','issued'))""",
            row["session_id"], now, row["order_id"], row["attempt_id"], row["session_id"],
        )
        session = await self._read("SELECT * FROM checkout_sessions WHERE order_id=?", row["order_id"])
        if session is None or session["external_session_id"] != row["session_id"]:
            raise SettlementInconsistency("provider binding conflict")
        if row["phase"] in {"sealed", "issued"}:
            await self._write(
                """UPDATE checkout_sessions SET state='sealed',updated_at=? WHERE order_id=?
                   AND external_session_id=? AND state='session_created' AND settlement_state='pending'
                   AND redirect_url IS NULL AND EXISTS (SELECT 1 FROM checkout_creation_attempts a
                     WHERE a.attempt_id=? AND a.order_id=checkout_sessions.order_id AND a.session_id=?
                     AND a.phase IN ('sealed','issued'))""",
                now, row["order_id"], row["session_id"], row["attempt_id"], row["session_id"],
            )
        session = await self._read("SELECT * FROM checkout_sessions WHERE order_id=?", row["order_id"])
        if session["external_session_id"] != row["session_id"]:
            raise SettlementInconsistency("mirror binding changed")
        permitted = {"session_created", "sealed", "redirect_issued", "expired"}
        if row["phase"] in {"sealed", "issued"} and session["settlement_state"] == "pending":
            permitted.discard("session_created")
        if session["state"] not in permitted:
            raise SettlementInconsistency("mirror did not reach a compatible forward state")
        if session["state"] == "expired" and session["settlement_state"] != "expired":
            raise SettlementInconsistency("mirror terminal state is inconsistent")
        if session["state"] == "redirect_issued" and not session["redirect_url"]:
            raise SettlementInconsistency("mirror issued state has no redirect")
