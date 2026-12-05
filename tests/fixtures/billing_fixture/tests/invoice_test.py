from billing.invoice import build_invoice_total


def test_invoice_total() -> None:
    assert build_invoice_total(50.0, 10.0) == 45.0
