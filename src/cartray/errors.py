class CartRayError(Exception):
    """Base class for expected CartRay domain failures."""


class CatalogueValidationError(CartRayError):
    pass


class CheckoutValidationError(CartRayError):
    pass


class CheckoutEmailAdmissionError(CheckoutValidationError):
    """Buyer email rejected before an order is admitted."""


class CheckoutProviderPolicyRejected(CheckoutValidationError):
    """Definitive merchant/provider policy mismatch, not invalid buyer input."""


class IdempotencyConflict(CartRayError):
    pass


class CheckoutInProgress(CartRayError):
    pass


class CheckoutRecoveryRequired(CheckoutInProgress):
    def __init__(self, code, attempt_state, retryable=False, retry_after_seconds=None):
        super().__init__(code)
        self.code = code
        self.attempt_state = attempt_state
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class WebhookValidationError(CartRayError):
    pass


class SettlementInconsistency(CartRayError):
    pass


class EmailAdmissionMismatch(SettlementInconsistency):
    """Authoritative provider email differs from frozen admission."""
