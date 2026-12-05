"""Invoice generation using billing.pricing."""

from billing.pricing import PricingRule, calculate_discount


def build_invoice_total(subtotal: float, percent_off: float) -> float:
    rule = PricingRule(percent_off=percent_off)
    return calculate_discount(subtotal, rule)
