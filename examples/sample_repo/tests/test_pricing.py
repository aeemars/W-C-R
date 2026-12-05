from billing.pricing import PricingRule, calculate_discount


def test_calculate_discount() -> None:
    assert calculate_discount(100.0, PricingRule(percent_off=20.0)) == 80.0
