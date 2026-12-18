"""Additive local schema; keep aligned with migration 0014."""

ATTEMPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkout_creation_attempts (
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
CREATE UNIQUE INDEX IF NOT EXISTS checkout_one_live_creation_attempt
ON checkout_creation_attempts(order_id) WHERE phase!='not_submitted';

CREATE TRIGGER IF NOT EXISTS checkout_attempt_immutable_identity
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

CREATE TRIGGER IF NOT EXISTS checkout_attempt_monotonic_phase
BEFORE UPDATE OF phase ON checkout_creation_attempts
WHEN NOT (NEW.phase=OLD.phase
  OR (OLD.phase='prepared' AND NEW.phase IN ('not_submitted','submission_unknown'))
  OR (OLD.phase='submission_unknown' AND NEW.phase='session_known')
  OR (OLD.phase='session_known' AND NEW.phase='sealed')
  OR (OLD.phase='sealed' AND NEW.phase='issued'))
BEGIN SELECT RAISE(ABORT, 'invalid attempt transition'); END;

CREATE TRIGGER IF NOT EXISTS checkout_attempt_no_delete
BEFORE DELETE ON checkout_creation_attempts
BEGIN SELECT RAISE(ABORT, 'attempt evidence cannot be deleted'); END;
"""
