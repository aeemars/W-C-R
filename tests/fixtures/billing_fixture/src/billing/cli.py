"""CLI entrypoint depending on invoice (2-hop from pricing)."""

from . import invoice


def run_cli(subtotal: float) -> float:
    return invoice.build_invoice_total(subtotal, 10.0)
