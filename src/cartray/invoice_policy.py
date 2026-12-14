"""Explicit merchant invoice presentation and inclusive-rate policy; no tax engine."""
import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation

from .errors import CheckoutValidationError


@dataclass(frozen=True)
class InvoicePolicy:
    seller_name: str
    tax_id_label: str
    tax_id_value: str
    tax_rate_id: str
    tax_country: str
    tax_percentage: str
    currency: str
    footer: str

    def __post_init__(self):
        limits = {"seller_name": 140, "tax_id_label": 30, "tax_id_value": 140, "footer": 500}
        for name, limit in limits.items():
            value = getattr(self, name)
            if (not isinstance(value, str) or not value or value != value.strip()
                    or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise CheckoutValidationError(f"invalid invoice {name}")
        for name, pattern in (("tax_rate_id", r"txr_[A-Za-z0-9]{1,100}"),
                              ("tax_country", r"[A-Z]{2}"), ("currency", r"[a-z]{3}"),
                              ("tax_percentage", r"(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,4})?")):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(pattern, value, re.ASCII):
                raise CheckoutValidationError(f"invalid invoice {name}")
        if not 0 < Decimal(self.tax_percentage) <= 100:
            raise CheckoutValidationError("invalid invoice tax_percentage")

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise CheckoutValidationError("invalid invoice policy fields")
        return cls(**value)

    @classmethod
    def from_json(cls, value):
        def unique(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise CheckoutValidationError("duplicate invoice policy field")
            return result
        if not isinstance(value, str) or len(value.encode()) > 4096:
            raise CheckoutValidationError("invalid invoice policy JSON")
        try:
            return cls.from_dict(json.loads(value, object_pairs_hook=unique))
        except (ValueError, TypeError, RecursionError) as error:
            raise CheckoutValidationError("invalid invoice policy JSON") from error

    def to_dict(self):
        return asdict(self)

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    async def verify_provider(self, client, line_items):
        rate = await client.get(f"/v1/tax_rates/{self.tax_rate_id}", {})
        try:
            percentage = Decimal(str(rate.get("percentage")))
        except InvalidOperation as error:
            raise CheckoutValidationError("invalid invoice tax rate") from error
        if (rate.get("id") != self.tax_rate_id or rate.get("livemode") is not False
                or rate.get("active") is not True or rate.get("inclusive") is not True
                or rate.get("country") != self.tax_country
                or not percentage.is_finite() or percentage != Decimal(self.tax_percentage)):
            raise CheckoutValidationError("invoice requires the approved TEST inclusive tax rate")
        for price_id, _quantity in line_items:
            price = await client.get(f"/v1/prices/{price_id}", {})
            if (price.get("id") != price_id or price.get("livemode") is not False
                    or type(price.get("unit_amount")) is not int or price["unit_amount"] < 0
                    or (price["unit_amount"] > 0 and price.get("tax_behavior") != "inclusive")
                    or price.get("currency") != self.currency):
                raise CheckoutValidationError("invoice requires matching TEST inclusive Prices")

    def stripe_fields(self, count):
        prefix = "invoice_creation[invoice_data]"
        result = {
            "billing_address_collection": "required",
            "customer_creation": "always",
            f"{prefix}[custom_fields][0][name]": "Supplier",
            f"{prefix}[custom_fields][0][value]": self.seller_name,
            f"{prefix}[custom_fields][1][name]": self.tax_id_label,
            f"{prefix}[custom_fields][1][value]": self.tax_id_value,
            f"{prefix}[footer]": self.footer,
            f"{prefix}[rendering_options][amount_tax_display]": "include_inclusive_tax",
        }
        for index in range(count):
            result[f"line_items[{index}][tax_rates][0]"] = self.tax_rate_id
        return result
