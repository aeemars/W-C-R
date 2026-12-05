"""Pricing rules and discount calculation."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PricingRule:
    percent_off: float


def calculate_discount(subtotal: float, rule: PricingRule) -> float:
    """Calculate the discounted total."""
    return round(subtotal * (1.0 - rule.percent_off / 100.0), 2)
