from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

AGING_BUCKETS: tuple[tuple[str, str], ...] = (
    ("0_30", "0–30 days"),
    ("31_60", "31–60 days"),
    ("61_90", "61–90 days"),
    ("90_plus", "90+ days"),
)


def aging_bucket(age_days: int) -> str:
    if age_days <= 30:
        return "0_30"
    if age_days <= 60:
        return "31_60"
    if age_days <= 90:
        return "61_90"
    return "90_plus"


def summarize_aging(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Group open invoices into age buckets and total the outstanding balance."""
    buckets: dict[str, dict[str, Any]] = {
        key: {"key": key, "label": label, "invoice_count": 0, "outstanding_minor": 0}
        for key, label in AGING_BUCKETS
    }
    total = 0
    count = 0
    for row in rows:
        outstanding = max(int(row["outstanding_minor"]), 0)
        if outstanding <= 0:
            continue
        key = aging_bucket(max(int(row["age_days"]), 0))
        buckets[key]["invoice_count"] += 1
        buckets[key]["outstanding_minor"] += outstanding
        total += outstanding
        count += 1
    return {"buckets": list(buckets.values()), "total_outstanding_minor": total, "invoice_count": count}
