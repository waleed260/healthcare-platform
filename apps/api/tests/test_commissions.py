from uuid import uuid4

from app.main import app
from app.modules.finance.aging import aging_bucket, summarize_aging
from app.modules.finance.commissions import commission_minor, provider_revenue, split_amount

A, B = uuid4(), uuid4()


def test_split_is_exact_and_proportional() -> None:
    assert split_amount(100, {A: 3, B: 1}) == {A: 75, B: 25}
    shares = split_amount(101, {A: 1, B: 1, None: 1})
    assert sum(shares.values()) == 101
    assert split_amount(0, {A: 1}) == {A: 0}
    assert split_amount(50, {A: 0}) == {A: 0}


def test_revenue_follows_payments_and_line_shares() -> None:
    inv1, inv2 = uuid4(), uuid4()
    revenue = provider_revenue(
        [(inv1, 500), (inv2, 1000), (uuid4(), 999)],  # last invoice has no lines: ignored
        {inv1: {A: 600, B: 400}, inv2: {A: 100, None: 300}},
    )
    assert revenue[A] == 300 + 250 and revenue[B] == 200 and revenue[None] == 750
    assert sum(revenue.values()) == 1500


def test_commission_rules() -> None:
    assert commission_minor(100_000, 2500) == 25_000
    assert commission_minor(100_000, 2500, active=False) == 0
    assert commission_minor(100_000, None) == 0 and commission_minor(-5, 1000) == 0
    assert commission_minor(999, 1) == 0


def test_aging_buckets_and_totals() -> None:
    assert [aging_bucket(d) for d in (0, 30, 31, 60, 61, 90, 91, 400)] == ["0_30", "0_30", "31_60", "31_60", "61_90", "61_90", "90_plus", "90_plus"]
    summary = summarize_aging([
        {"age_days": 5, "outstanding_minor": 1000},
        {"age_days": 45, "outstanding_minor": 2000},
        {"age_days": 120, "outstanding_minor": 3000},
        {"age_days": 120, "outstanding_minor": 0},
    ])
    totals = {b["key"]: b for b in summary["buckets"]}
    assert totals["0_30"]["invoice_count"] == 1 and totals["0_30"]["outstanding_minor"] == 1000
    assert totals["31_60"]["outstanding_minor"] == 2000
    assert totals["61_90"]["invoice_count"] == 0
    assert totals["90_plus"]["outstanding_minor"] == 3000
    assert summary["total_outstanding_minor"] == 6000 and summary["invoice_count"] == 3


def test_routes_registered() -> None:
    paths = set(app.openapi()["paths"])
    assert {"/api/v1/finance/commission-rules", "/api/v1/finance/commission-rules/{doctor_id}", "/api/v1/finance/provider-revenue", "/api/v1/finance/outstanding-aging"} <= paths
