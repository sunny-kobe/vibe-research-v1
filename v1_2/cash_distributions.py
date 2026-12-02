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
    published_date: date
    source: str

    def __post_init__(self):
        if not (self.published_date <= self.record_date < self.ex_date <= self.pay_date
                and isfinite(self.cash_per_share) and self.cash_per_share > 0
                and self.source.startswith("https://")):
            raise ValueError("INVALID_CASH_DISTRIBUTION")


def parse_distributions(raw, symbol):
    payload = json.loads(raw)
    if (type(payload.get("version")) is not int or payload["version"] != 1
            or payload["symbol"] != symbol or payload["currency"] != "CNY"):
        raise ValueError("CASH_DISTRIBUTION_SCOPE_MISMATCH")
    if any(isinstance(row["cash_per_share"], bool) for row in payload["events"]):
        raise ValueError("INVALID_CASH_DISTRIBUTION")
    return [
        CashDistribution(
            date.fromisoformat(row["record_date"]), date.fromisoformat(row["ex_date"]),
            date.fromisoformat(row["pay_date"]), float(row["cash_per_share"]),
            date.fromisoformat(row["published_date"]), row["source"],
        )
        for row in payload["events"]
    ]


class DistributionLedger:
    def __init__(self, events, days):
        keys = [(event.record_date, event.ex_date, event.pay_date) for event in events]
        if len(set(keys)) != len(keys):
            raise ValueError("DUPLICATE_CASH_DISTRIBUTION")
        self.events = sorted(events, key=lambda event: event.record_date)
        first, last = min(days), max(days)
        for event in self.events:
            if first <= event.record_date <= last and event.record_date not in days:
                raise ValueError("DISTRIBUTION_RECORD_BAR_MISSING")
            if first <= event.ex_date <= last and event.ex_date not in days:
                raise ValueError("DISTRIBUTION_EX_BAR_MISSING")
        self.entitlements = {}
        self.due = {}
        self.receivable = 0.0
        self.paid = 0.0
        self.payments = []

    def open(self, day):
        for event in self.events:
            if event.ex_date == day and event in self.entitlements:
                entitled = self.entitlements[event]
                self.due[event] = entitled
                self.receivable += entitled

    def close(self, day, shares):
        for event in self.events:
            if event.record_date == day and shares > 0:
                self.entitlements[event] = shares * event.cash_per_share
        cash = 0.0
        for event, amount in list(self.due.items()):
            if event.pay_date <= day:
                cash += amount
                del self.due[event]
                self.payments.append({"record_date": event.record_date.isoformat(), "ex_date": event.ex_date.isoformat(),
                                      "pay_date": event.pay_date.isoformat(), "credited_on": day.isoformat(),
                                      "amount_cny": amount, "source": event.source})
        self.receivable = sum(self.due.values())
        self.paid += cash
        return cash
