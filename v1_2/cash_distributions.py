"""Apply explicitly documented cash distributions to an unadjusted price ledger."""

from dataclasses import dataclass
from datetime import date
import json
from math import isfinite


@dataclass(frozen=True)
class CashDistribution:
    record_date: date
    ex_date: date
    pay_date: date
    cash_per_share: float
    published_date: date | None
    source: str
    currency: str = "CNY"

    def __post_init__(self):
        if self.currency == "CNY":
            dates_valid = (self.published_date is not None
                           and self.published_date <= self.record_date < self.ex_date <= self.pay_date)
        else:
            dates_valid = (self.currency == "USD" and self.ex_date <= self.record_date <= self.pay_date
                           and (self.published_date is None or self.published_date <= self.ex_date))
        if not (dates_valid and isfinite(self.cash_per_share) and self.cash_per_share > 0
                and isinstance(self.source, str) and self.source.startswith("https://")):
            raise ValueError("INVALID_CASH_DISTRIBUTION")


def parse_distributions(raw, symbol, currency="CNY"):
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1
            or payload.get("symbol") != symbol or payload.get("currency") != currency
            or currency not in {"CNY", "USD"}):
        raise ValueError("CASH_DISTRIBUTION_SCOPE_MISMATCH")
    if any(isinstance(row["cash_per_share"], bool) for row in payload["events"]):
        raise ValueError("INVALID_CASH_DISTRIBUTION")
    return [
        CashDistribution(
            date.fromisoformat(row["record_date"]), date.fromisoformat(row["ex_date"]),
            date.fromisoformat(row["pay_date"]), float(row["cash_per_share"]),
            date.fromisoformat(row["published_date"]) if row.get("published_date") is not None else None,
            row["source"], currency,
        )
        for row in payload["events"]
    ]


class DistributionLedger:
    def __init__(self, events, days, currency="CNY"):
        if any(event.currency != currency for event in events):
            raise ValueError("CASH_DISTRIBUTION_SCOPE_MISMATCH")
        self.currency = currency
        keys = [(event.record_date, event.ex_date, event.pay_date) for event in events]
        if len(set(keys)) != len(keys):
            raise ValueError("DUPLICATE_CASH_DISTRIBUTION")
        self.events = sorted(events, key=lambda event: event.record_date)
        first, last = min(days), max(days)
        for event in self.events:
            if currency == "CNY" and first <= event.record_date <= last and event.record_date not in days:
                raise ValueError("DISTRIBUTION_RECORD_BAR_MISSING")
            if first <= event.ex_date <= last and event.ex_date not in days:
                raise ValueError("DISTRIBUTION_EX_BAR_MISSING")
        self.entitlements = {}
        self.due = {}
        self.receivable = 0.0
        self.paid = 0.0
        self.payments = []

    def open(self, day, shares):
        for event in self.events:
            if event.ex_date != day:
                continue
            # A US sale at the ex-date open retains the entitlement, and a purchase does not acquire it.
            entitled = shares * event.cash_per_share if self.currency == "USD" else self.entitlements.get(event, 0)
            if entitled > 0:
                self.due[event] = entitled
                self.receivable += entitled

    def close(self, day, shares):
        for event in self.events:
            if self.currency == "CNY" and event.record_date == day and shares > 0:
                self.entitlements[event] = shares * event.cash_per_share
        cash = 0.0
        for event, amount in list(self.due.items()):
            if event.pay_date <= day:
                cash += amount
                del self.due[event]
                payment = {"record_date": event.record_date.isoformat(), "ex_date": event.ex_date.isoformat(),
                           "pay_date": event.pay_date.isoformat(), "credited_on": day.isoformat(),
                           "amount": amount, "currency": self.currency, "source": event.source}
                if self.currency == "CNY":
                    payment["amount_cny"] = amount
                self.payments.append(payment)
        self.receivable = sum(self.due.values())
        self.paid += cash
        return cash
