#!/usr/bin/env python3
"""Compare Alectra Time-of-Use (TOU) billing against the Tiered plan.

Usage:
    .venv/bin/python analyze.py statement1.pdf statement2.pdf dir_of_pdfs/ ...

For each statement it extracts the billing period and the TOU kWh lines
(Summer/Winter x On/Mid/Off-peak), re-prices the same kWh on the Tiered plan
using the OEB rate in effect on those dates, and reports the difference.

Only the commodity (supply) charge differs between the plans. Delivery and
regulatory charges are identical, so they are excluded. HST (13%) is shown as
an estimate; the Ontario Electricity Rebate (which changed on 2026-11-01) is
NOT modelled.

Positive "savings" = Tiered would have been cheaper than TOU.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Generic, Iterable, Iterator, TypeVar

import pdfplumber
import yaml

HST = 0.13
# Tier threshold is a monthly figure; scaled by days/this for the billing
# period. ASSUMPTION: 365/12. Adjust if the utility prorates differently.
DAYS_PER_MONTH = 365 / 12


# ---------------------------------------------------------------------------
# Domain primitives
# ---------------------------------------------------------------------------
class Season:
    SUMMER = "Summer"  # May 1 - Oct 31
    WINTER = "Winter"  # Nov 1 - Apr 30

    @staticmethod
    def of(d: date) -> str:
        return Season.SUMMER if 5 <= d.month <= 10 else Season.WINTER


@dataclass(frozen=True)
class TouLine:
    """One 'Summer On-Peak 76.162 kWh @ $0.203 $15.46' line from a bill."""

    season: str
    kind: str  # On / Mid / Off
    kwh: float
    billed_rate: float
    billed_amount: float


@dataclass(frozen=True)
class Segment:
    """The part of a billing period that falls in one season."""

    season: str
    start: date  # first day of the segment within the period
    days: int
    lines: tuple[TouLine, ...]

    @property
    def kwh(self) -> float:
        return sum(l.kwh for l in self.lines)


@dataclass(frozen=True)
class Statement:
    path: Path
    start: date
    end: date  # exclusive
    lines: tuple[TouLine, ...]

    @property
    def kwh(self) -> float:
        return sum(l.kwh for l in self.lines)

    def kwh_by_kind(self, kind: str) -> float:
        """Total kWh for On / Mid / Off peak, across seasons."""
        return sum(l.kwh for l in self.lines if l.kind == kind)

    @property
    def billed_tou_cost(self) -> float:
        return round(sum(l.billed_amount for l in self.lines), 2)

    def segments(self) -> list[Segment]:
        """Split the period by season (rates and thresholds change at season edges)."""
        days: dict[str, int] = {}
        first: dict[str, date] = {}
        d = self.start
        while d < self.end:
            s = Season.of(d)
            days[s] = days.get(s, 0) + 1
            first.setdefault(s, d)
            d += timedelta(days=1)

        total = max((self.end - self.start).days, 1)
        out = []
        for season in sorted({l.season for l in self.lines}):
            out.append(
                Segment(
                    season,
                    first.get(season, self.start),
                    days.get(season) or total,
                    tuple(l for l in self.lines if l.season == season),
                )
            )
        return out


# ---------------------------------------------------------------------------
# Rate schedules: dated lookup tables
# ---------------------------------------------------------------------------
R = TypeVar("R")


@dataclass(frozen=True)
class RatePeriod(Generic[R]):
    start: date  # inclusive
    end: date  # inclusive
    rates: R

    def covers(self, d: date) -> bool:
        return self.start <= d <= self.end


class RateSchedule(Generic[R]):
    """Rates for explicit, inclusive date ranges. Never guesses: a date not
    inside any period raises an error naming the plan and the covered ranges."""

    def __init__(self, name: str, periods: Iterable[RatePeriod[R]]):
        self.name = name
        self._periods = sorted(periods, key=lambda p: p.start)
        for p in self._periods:
            if p.end < p.start:
                raise ValueError(f"{name}: period {p.start}..{p.end} ends before it starts")
        for prev, nxt in zip(self._periods, self._periods[1:]):
            if nxt.start <= prev.end:
                raise ValueError(
                    f"{name}: periods overlap ({prev.start}..{prev.end} and {nxt.start}..{nxt.end})"
                )

    def at(self, d: date) -> R:
        for p in self._periods:
            if p.covers(d):
                return p.rates
        covered = ", ".join(f"{p.start}..{p.end}" for p in self._periods) or "none"
        raise ValueError(f"No {self.name} rate defined for {d} (covered: {covered}); add it to rates.yaml")

    def require_coverage(self, start: date, end: date) -> None:
        """Every billed day in [start, end) must have a rate."""
        d = start
        while d < end:
            self.at(d)
            d += timedelta(days=1)


@dataclass(frozen=True)
class TouRates:
    on: float
    mid: float
    off: float

    def for_kind(self, kind: str) -> float:
        return {"On": self.on, "Mid": self.mid, "Off": self.off}[kind]


@dataclass(frozen=True)
class TieredRates:
    tier1: float
    tier2: float


DEFAULT_RATES_FILE = Path(__file__).with_name("rates.yaml")


@dataclass(frozen=True)
class RateConfig:
    """Rate tables loaded from a YAML file (see rates.yaml)."""

    tou: RateSchedule[TouRates]
    tiered: RateSchedule[TieredRates]
    thresholds: dict[str, float]

    @classmethod
    def load(cls, path: Path = DEFAULT_RATES_FILE) -> "RateConfig":
        try:
            with open(path) as f:
                raw = yaml.safe_load(f)
            thresholds = {
                Season.SUMMER: float(raw["thresholds"]["summer"]),
                Season.WINTER: float(raw["thresholds"]["winter"]),
            }
            return cls(
                RateSchedule(
                    "TOU",
                    (
                        RatePeriod(e["start"], e["end"], TouRates(float(e["on_peak"]), float(e["mid_peak"]), float(e["off_peak"])))
                        for e in raw["tou"]
                    ),
                ),
                RateSchedule(
                    "Tiered",
                    (
                        RatePeriod(e["start"], e["end"], TieredRates(float(e["tier1"]), float(e["tier2"])))
                        for e in raw["tiered"]
                    ),
                ),
                thresholds,
            )
        except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as e:
            raise SystemExit(f"Could not load rates from {path}: {e!r}")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
class StatementParser:
    TOU_LINE = re.compile(
        r"(Summer|Winter)\s+(On|Mid|Off)-Peak\s+([\d,]+\.?\d*)\s*kWh\s*@\s*\$([\d.]+)\s+\$([\d,]+\.\d{2})"
    )
    PERIOD = re.compile(r"(\d{2}/\d{2}/\d{4})\s+(\d{2}/\d{2}/\d{4})\s+(\d+)\s")

    def parse(self, path: Path) -> Statement:
        with pdfplumber.open(path) as pdf:
            text = "\n".join(p.extract_text() or "" for p in pdf.pages)

        m = self.PERIOD.search(text)
        if not m:
            raise ValueError("billing period not found")
        start = datetime.strptime(m.group(1), "%m/%d/%Y").date()
        end = datetime.strptime(m.group(2), "%m/%d/%Y").date()

        lines = tuple(
            TouLine(s, k, float(kwh.replace(",", "")), float(r), float(a.replace(",", "")))
            for s, k, kwh, r, a in self.TOU_LINE.findall(text)
        )
        if not lines:
            raise ValueError("no Time-of-Use kWh lines found (is this a tiered bill?)")
        return Statement(path, start, end, lines)


# ---------------------------------------------------------------------------
# Plans: each knows how to price a statement's usage
# ---------------------------------------------------------------------------
class Plan(ABC):
    name: str

    @abstractmethod
    def cost(self, statement: Statement) -> float:
        """Supply cost ($) for the statement's usage under this plan."""


class TouPlan(Plan):
    """Re-prices usage from the rate lookup (the bill's own figure is
    Statement.billed_tou_cost; this is a cross-check)."""

    name = "TOU"

    def __init__(self, schedule: RateSchedule[TouRates]):
        self.schedule = schedule

    def cost(self, statement: Statement) -> float:
        self.schedule.require_coverage(statement.start, statement.end)
        total = 0.0
        for seg in statement.segments():
            rates = self.schedule.at(seg.start)
            total += sum(l.kwh * rates.for_kind(l.kind) for l in seg.lines)
        return round(total, 2)


class TieredPlan(Plan):
    name = "Tiered"

    def __init__(
        self,
        schedule: RateSchedule[TieredRates],
        thresholds: dict[str, float],
        days_per_month: float = DAYS_PER_MONTH,
    ):
        self.schedule = schedule
        self.thresholds = thresholds
        self.days_per_month = days_per_month

    def cost(self, statement: Statement) -> float:
        self.schedule.require_coverage(statement.start, statement.end)
        total = 0.0
        for seg in statement.segments():
            threshold = self.thresholds[seg.season] * seg.days / self.days_per_month
            rates = self.schedule.at(seg.start)
            total += min(seg.kwh, threshold) * rates.tier1
            total += max(seg.kwh - threshold, 0.0) * rates.tier2
        return round(total, 2)


# ---------------------------------------------------------------------------
# Comparison and reporting
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Comparison:
    statement: Statement
    tou_cost: float  # as billed
    tou_cost_lookup: float  # re-priced from the lookup table
    tiered_cost: float

    @property
    def savings(self) -> float:
        """Positive = Tiered was cheaper."""
        return self.tou_cost - self.tiered_cost

    @property
    def rates_consistent(self) -> bool:
        return abs(self.tou_cost - self.tou_cost_lookup) < 0.05


class Analyzer:
    def __init__(self, parser: StatementParser, tou: TouPlan, tiered: TieredPlan):
        self.parser = parser
        self.tou = tou
        self.tiered = tiered
        self.errors: list[tuple[Path, Exception]] = []

    def compare(self, statement: Statement) -> Comparison:
        return Comparison(
            statement,
            statement.billed_tou_cost,
            self.tou.cost(statement),
            self.tiered.cost(statement),
        )

    def analyze(self, paths: Iterable[Path]) -> list[Comparison]:
        results = []
        for path in paths:
            try:
                results.append(self.compare(self.parser.parse(path)))
            except Exception as e:  # keep going; report at the end
                self.errors.append((path, e))
        return sorted(results, key=lambda c: c.statement.start)


class Report:
    HEADER = f"{'Period':<23}{'kWh':>9}{'TOU $':>9}{'Tiered $':>10}{'Savings $':>11}{'w/HST $':>9}"

    def __init__(self, comparisons: list[Comparison]):
        self.comparisons = comparisons

    @property
    def total_kwh(self) -> float:
        return sum(c.statement.kwh for c in self.comparisons)

    @property
    def total_tou(self) -> float:
        return sum(c.tou_cost for c in self.comparisons)

    @property
    def total_tiered(self) -> float:
        return sum(c.tiered_cost for c in self.comparisons)

    @property
    def total_savings(self) -> float:
        return self.total_tou - self.total_tiered

    def _row(self, label: str, kwh: float, tou: float, tiered: float, note: str = "") -> str:
        s = tou - tiered
        return f"{label:<23}{kwh:>9.1f}{tou:>9.2f}{tiered:>10.2f}{s:>11.2f}{s * (1 + HST):>9.2f}{note}"

    def render(self) -> str:
        rule = "-" * len(self.HEADER)
        out = [self.HEADER, rule]
        for c in self.comparisons:
            st = c.statement
            note = "" if c.rates_consistent else "  (billed vs lookup TOU differ!)"
            out.append(
                self._row(f"{st.start:%Y-%m-%d}..{st.end:%m-%d}", st.kwh, c.tou_cost, c.tiered_cost, note)
            )
        out += [rule, self._row("TOTAL", self.total_kwh, self.total_tou, self.total_tiered), ""]

        n = len(self.comparisons)
        if self.total_savings > 0:
            out.append(f"Tiered would have saved ~${self.total_savings:.2f} pre-tax over {n} statement(s): consider switching.")
        else:
            out.append(f"TOU was cheaper by ~${-self.total_savings:.2f} pre-tax over {n} statement(s): stay on TOU.")
        out.append("Supply charge only; delivery/regulatory are identical. OER not modelled.")
        return "\n".join(out)


class CsvExporter:
    """One row per statement, so the parsed values can be checked by eye
    against the PDFs."""

    COLUMNS = [
        "file", "period_start", "period_end", "days", "total_kwh",
        "on_peak_kwh", "mid_peak_kwh", "off_peak_kwh",
        "tou_cost", "tiered_cost", "tiered_saved",
    ]

    def __init__(self, comparisons: list[Comparison]):
        self.comparisons = comparisons

    def write(self, path: Path) -> None:
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(self.COLUMNS)
            for c in self.comparisons:
                st = c.statement
                w.writerow([
                    st.path.name, st.start.isoformat(), st.end.isoformat(),
                    (st.end - st.start).days, f"{st.kwh:.3f}",
                    f"{st.kwh_by_kind('On'):.3f}", f"{st.kwh_by_kind('Mid'):.3f}", f"{st.kwh_by_kind('Off'):.3f}",
                    f"{c.tou_cost:.2f}", f"{c.tiered_cost:.2f}", f"{c.savings:.2f}",
                ])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def expand(paths: Iterable[str]) -> Iterator[Path]:
    for p in map(Path, paths):
        if p.is_dir():
            yield from sorted(p.glob("*.pdf"))
        else:
            yield p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", help="PDF files and/or directories of PDFs")
    ap.add_argument("--rates", type=Path, default=DEFAULT_RATES_FILE, help="rates YAML file (default: rates.yaml next to this script)")
    ap.add_argument("--csv", type=Path, default=Path("statements.csv"), help="write one row per statement to this CSV (default: statements.csv in the current directory)")
    args = ap.parse_args(argv)

    rates = RateConfig.load(args.rates)
    analyzer = Analyzer(StatementParser(), TouPlan(rates.tou), TieredPlan(rates.tiered, rates.thresholds))
    comparisons = analyzer.analyze(expand(args.paths))
    for path, err in analyzer.errors:
        print(f"! skipped {path.name}: {err}", file=sys.stderr)
    if not comparisons:
        return 1
    print(Report(comparisons).render())
    CsvExporter(comparisons).write(args.csv)
    print(f"Wrote {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
