from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .models import CheckoutRedirect, CheckoutSpec


class PaymentGateway(Protocol):
    def prepare_customer(self, order_id, admission) -> str: ...
    async def resolve_customer(self, order, preparation, customer_id): ...
    async def create_checkout(self, spec: CheckoutSpec) -> CheckoutRedirect: ...
    def prepare_create(self, spec: CheckoutSpec) -> dict: ...
    async def submit_create(self, attempt, spec, before_transport, checkpoint) -> None: ...
    async def resume_session(self, attempt, spec): ...


@dataclass
class FakePaymentGateway:
    """Tiny deterministic test seam, intentionally not a Stripe simulator."""

    requests: list[CheckoutSpec] = field(default_factory=list)
    redirects: dict[str, CheckoutRedirect] = field(default_factory=dict)

    def prepare_customer(self, order_id, admission):
        from .attempts import customer_request
        return customer_request(order_id, admission)

    async def resolve_customer(self, order, preparation, customer_id):
        return customer_id or "cus_" + order.order_id.replace("_", "")

    def prepare_create(self, spec):
        from dataclasses import asdict

        from .stripe import _checkout_session_form
        return {"spec": asdict(spec), "form": _checkout_session_form(spec)}

    async def submit_create(self, attempt, spec, before_transport, checkpoint):
        await before_transport()
        redirect = await self.create_checkout(spec)
        self.redirects[spec.idempotency_key] = redirect
        await checkpoint(redirect.session_id, None, "absent")

    async def resume_session(self, attempt, spec):
        redirect = self.redirects.get(spec.idempotency_key)
        if redirect is None or redirect.session_id != attempt["session_id"]:
            raise RuntimeError("synthetic session unavailable")
        return redirect

    async def create_checkout(self, spec: CheckoutSpec) -> CheckoutRedirect:
        self.requests.append(spec)
        return self.redirects.setdefault(
            spec.idempotency_key,
            CheckoutRedirect(
                session_id=f"cr_test_{len(self.redirects) + 1:06d}",
                url=f"https://checkout.invalid/{spec.order_id}",
            ),
        )
