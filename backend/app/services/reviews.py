"""Weekly and monthly reviews: what the AI did over a finished period, and why.

Each review has two parts. The numbers (return next to the benchmark, trades,
realised gains) are calculated from the recorded fills. The story is written by
the model from the period's own session summaries, trade reasons and notes, so
the owner can follow the experiment without reading every daily run.

A review is written once, after its period has ended, and then kept.
"""

import calendar
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.agent.service import _clip, _outcome
from app.llm.client import LLMClient
from app.models import (
    AgentRun,
    AgentRunStatus,
    Execution,
    OrderSide,
    OrderStatus,
    PortfolioReview,
)
from app.services.market_data import MarketDataService
from app.services.performance import EASTERN, PerformanceService, ValuePoint, eastern_date
from app.services.portfolio import PortfolioService
from app.trading.service import apply_fill

WEEK, MONTH = "week", "month"
# A first run has every past period to write; spread a long backlog over several
# days so the daily job stays well inside its time limit.
MAX_REVIEWS_PER_RUN = 6
# How much of each session's text the model is shown.
SUMMARY_CHARS = 800
REASON_CHARS = 400
NOTES_CHARS = 600
WORD_LIMIT = {WEEK: 250, MONTH: 400}

SYSTEM_PROMPT = """\
You write the {adjective} review of AlphaLab, a simulated stock portfolio run by an AI \
trader, for the portfolio's owner. The owner is not a trading expert. They want to \
understand what the AI did and why without reading every daily log.

You are given the period's numbers, which are exact, and the trader's own record of each \
session: its summary, the reason it gave for every trade, and the notes it left for itself.

Write in plain English, in the third person ("the AI"). Explain any trading term you \
can't avoid. Use exactly these four headings, each on its own line in bold, each followed \
by a short paragraph or a few "- " bullets:

**What happened**
The result for the period next to {benchmark}, and the main moves, in two or three sentences.

**Why it made those moves**
The reasoning behind the main buys and sells, and any change of mind during the period.

**What worked and what didn't**
Judged only from the numbers given: the return next to {benchmark}, realised gains and \
losses, and rejected orders.

**What it is watching next**
From its most recent notes.

Rules:
- Use only the facts provided. Don't add news, forecasts or reasons the record doesn't \
contain. If the record doesn't explain something, say so.
- Quote numbers as given; don't calculate new ones.
- Be straightforward about losses and mistakes.
- At most {words} words. No tables and no other headings.
"""


class ReviewError(Exception):
    """A review could not be written; it will be tried again on the next run."""


@dataclass(frozen=True, order=True)
class Period:
    end: date
    start: date
    kind: str


def week_of(day: date) -> Period:
    start = day - timedelta(days=day.weekday())
    return Period(start + timedelta(days=6), start, WEEK)


def month_of(day: date) -> Period:
    last = calendar.monthrange(day.year, day.month)[1]
    return Period(day.replace(day=last), day.replace(day=1), MONTH)


def _money(value: Decimal) -> float:
    return round(float(value), 2)


def _pct(end: Decimal, start: Decimal) -> float:
    return round(float((end / start - 1) * 100), 2)


class ReviewService:
    def __init__(
        self,
        session: Session,
        market: MarketDataService,
        # Called only when a review is actually written, so reading reviews never touches AWS.
        llm: Callable[[], LLMClient],
        benchmark: str = "SPY",
        max_tokens: int = 4096,
    ):
        self.session = session
        self.market = market
        self.llm = llm
        self.benchmark = benchmark
        self.max_tokens = max_tokens
        self.portfolios = PortfolioService(session)

    def list_reviews(self, portfolio_id: uuid.UUID) -> list[PortfolioReview]:
        self.portfolios.get_portfolio(portfolio_id)
        return list(
            self.session.scalars(
                select(PortfolioReview)
                .where(PortfolioReview.portfolio_id == portfolio_id)
                .order_by(PortfolioReview.period_end.desc())
            )
        )

    def write_due(
        self, portfolio_id: uuid.UUID, today: date, limit: int = MAX_REVIEWS_PER_RUN
    ) -> list[PortfolioReview]:
        """Write the review for every finished week and month that doesn't have one yet,
        most recent first. Each is saved as it is written, so a failure keeps the earlier ones."""
        due = self._due(portfolio_id, today)[:limit]
        if not due:
            return []
        history = PerformanceService(self.session, self.market, self.benchmark).value_history(
            portfolio_id
        )
        if history.stale:
            # Don't store numbers built from missing prices; they would never be corrected.
            raise ReviewError("Market data is unavailable, so the period's return can't be trusted")
        executions = list(
            self.session.scalars(
                select(Execution)
                .where(Execution.portfolio_id == portfolio_id)
                .order_by(Execution.executed_at)
            )
        )
        written = []
        for period in due:
            runs = self._runs(portfolio_id, period)
            stats = self._stats(period, executions, history.points, runs)
            review = self._write(portfolio_id, period, stats, runs)
            self.session.add(review)
            self.session.commit()
            written.append(review)
        return written

    def _due(self, portfolio_id: uuid.UUID, today: date) -> list[Period]:
        """Finished periods the AI was active in that have no review yet, newest first."""
        started = self.session.scalars(
            select(AgentRun.started_at).where(
                AgentRun.portfolio_id == portfolio_id,
                AgentRun.status == AgentRunStatus.COMPLETED,
            )
        )
        periods = {
            p for d in {eastern_date(at) for at in started} for p in (week_of(d), month_of(d))
        }
        done = {
            (kind, start)
            for kind, start in self.session.execute(
                select(PortfolioReview.period_type, PortfolioReview.period_start).where(
                    PortfolioReview.portfolio_id == portfolio_id
                )
            )
        }
        return sorted(
            (p for p in periods if p.end < today and (p.kind, p.start) not in done), reverse=True
        )

    def _runs(self, portfolio_id: uuid.UUID, period: Period) -> list[AgentRun]:
        """Every run in the period, oldest first, without the bulky transcripts."""
        start = datetime.combine(period.start, time(0), EASTERN)
        end = datetime.combine(period.end + timedelta(days=1), time(0), EASTERN)
        return list(
            self.session.scalars(
                select(AgentRun)
                .where(
                    AgentRun.portfolio_id == portfolio_id,
                    AgentRun.started_at >= start,
                    AgentRun.started_at < end,
                )
                .options(defer(AgentRun.transcript), defer(AgentRun.input_snapshot))
                .order_by(AgentRun.started_at)
            )
        )

    def _stats(
        self,
        period: Period,
        executions: list[Execution],
        points: list[ValuePoint],
        runs: list[AgentRun],
    ) -> dict[str, Any]:
        positions: dict[str, tuple[Decimal, Decimal]] = {}
        trades, opened, closed = [], [], []
        realized = Decimal("0")
        for e in executions:
            day = eastern_date(e.executed_at)
            if day > period.end:
                break
            quantity, average_cost = positions.get(e.symbol, (Decimal("0"), Decimal("0")))
            positions[e.symbol] = apply_fill(quantity, average_cost, e.side, e.quantity, e.price)
            if day < period.start:
                continue
            trade: dict[str, Any] = {
                "date": day.isoformat(),
                "symbol": e.symbol,
                "side": e.side.value,
                "quantity": float(e.quantity),
                "price": _money(e.price),
                "amount": _money(e.gross_amount),
            }
            if e.side is OrderSide.SELL:
                # Against the average price paid for the shares, as the dashboard shows it.
                gain = (e.price - average_cost) * e.quantity
                realized += gain
                trade["realized_gain"] = _money(gain)
            trades.append(trade)
            if quantity == 0:
                opened.append(e.symbol)
            if positions[e.symbol][0] == 0:
                closed.append(e.symbol)

        statuses = [r.status for r in runs]
        return {
            "benchmark": self.benchmark,
            **self._performance(period, points),
            "sessions": {
                "completed": statuses.count(AgentRunStatus.COMPLETED),
                "failed": statuses.count(AgentRunStatus.FAILED),
                "skipped": statuses.count(AgentRunStatus.SKIPPED),
            },
            "trades": trades,
            "opened": list(dict.fromkeys(opened)),
            "closed": list(dict.fromkeys(closed)),
            "realized_gain": _money(realized),
            "rejected": [
                {
                    "date": eastern_date(r.started_at).isoformat(),
                    "symbol": d.symbol,
                    "side": d.side.value,
                    "quantity": float(d.quantity),
                    "reason": d.order.rejection_reason,
                }
                for r in runs
                for d in r.decisions
                if d.order and d.order.status is OrderStatus.REJECTED
            ],
            "holdings_at_end": [
                {"symbol": symbol, "quantity": float(quantity)}
                for symbol, (quantity, _) in sorted(positions.items())
                if quantity > 0
            ],
        }

    @staticmethod
    def _performance(period: Period, points: list[ValuePoint]) -> dict[str, Any]:
        """Value at the last close before the period and at the last close within it."""
        within = [p for p in points if p.date <= period.end]
        if not within:
            return {}
        before = [p for p in points if p.date < period.start]
        start, end = (before[-1] if before else points[0]), within[-1]
        result: dict[str, Any] = {
            "start_value": _money(start.value),
            "end_value": _money(end.value),
            "return_pct": _pct(end.value, start.value),
        }
        if start.benchmark_value and end.benchmark_value:
            result["benchmark_return_pct"] = _pct(end.benchmark_value, start.benchmark_value)
        return result

    def _write(
        self, portfolio_id: uuid.UUID, period: Period, stats: dict[str, Any], runs: list[AgentRun]
    ) -> PortfolioReview:
        llm = self.llm()
        record = {
            "period": {
                "type": period.kind,
                "start": period.start.isoformat(),
                "end": period.end.isoformat(),
            },
            "numbers": stats,
            "sessions": [
                self._session_record(r) for r in runs if r.status is AgentRunStatus.COMPLETED
            ],
        }
        system = SYSTEM_PROMPT.format(
            adjective="weekly" if period.kind == WEEK else "monthly",
            benchmark=self.benchmark,
            words=WORD_LIMIT[period.kind],
        )
        message = {
            "role": "user",
            "content": [{"text": "The record for this period (JSON):\n" + json.dumps(record)}],
        }
        # Don't hold a database transaction open while the model is writing.
        self.session.commit()
        response = llm.converse(system, [message], [], self.max_tokens)
        text = "\n".join(b["text"] for b in response.message["content"] if "text" in b).strip()
        if response.stop_reason != "end_turn" or not text:
            raise ReviewError(
                f"Model did not finish the {period.kind} review for {period.start} "
                f"({response.stop_reason})"
            )
        return PortfolioReview(
            portfolio_id=portfolio_id,
            period_type=period.kind,
            period_start=period.start,
            period_end=period.end,
            stats=stats,
            narrative=text,
            model_id=llm.model_id,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
        )

    @staticmethod
    def _session_record(run: AgentRun) -> dict[str, Any]:
        return {
            "date": eastern_date(run.started_at).isoformat(),
            "summary": _clip(run.summary, SUMMARY_CHARS),
            "notes_for_next_session": _clip(run.notes, NOTES_CHARS),
            "trades": [
                {
                    "symbol": d.symbol,
                    "side": d.side.value,
                    "quantity": float(d.quantity),
                    "reason": _clip(d.rationale, REASON_CHARS),
                    "result": _outcome(d.order),
                }
                for d in run.decisions
            ],
        }
