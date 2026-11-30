from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.agent.service import AgentRunService
from app.daily_run import write_reviews
from app.services.market_data import MarketDataService
from app.services.performance import eastern_date
from app.services.portfolio import PortfolioService
from app.services.reviews import MONTH, WEEK, ReviewError, ReviewService, month_of, week_of
from app.strategies.ai import AITradingStrategy
from app.trading.service import ExecutionSettings, TradingService
from tests.fakes import Clock, FakeLLM, FakeMarketDataProvider, final, history, propose

WATCHLIST = ["AAPL", "MSFT", "SPY"]


@pytest.fixture
def provider() -> FakeMarketDataProvider:
    return FakeMarketDataProvider(
        {"AAPL": Decimal("100"), "MSFT": Decimal("400"), "SPY": Decimal("500")}
    )


@pytest.fixture
def clock() -> Clock:
    # Runs, fills and cash are stamped by the database, so start from the real time.
    return Clock(datetime.now(UTC))


@pytest.fixture
def market(session, provider, clock) -> MarketDataService:
    return MarketDataService(session, provider, now=clock)


@pytest.fixture
def portfolio(session):
    return PortfolioService(session).create_portfolio("AI", Decimal("1000000"), "ai-trading-v1")


def trade(session, market, portfolio, *turns) -> None:
    AgentRunService(
        session,
        market,
        TradingService(session, market, ExecutionSettings()),
        strategy_for=lambda _: AITradingStrategy(FakeLLM(list(turns))),
        watchlist=WATCHLIST,
    ).run(portfolio.id)


def a_period_of_trading(session, market, provider, clock, portfolio) -> None:
    """Buy 10 AAPL at $100 (plus a rejected oversized order), then sell 4 at $110."""
    trade(
        session,
        market,
        portfolio,
        history("AAPL", "MSFT"),
        propose("AAPL", "BUY", 10, "AAPL is up 8% this month", n=1),
        propose("MSFT", "BUY", 1000, "MSFT too", n=2),
        final("Bought AAPL on momentum."),
    )
    provider.prices["AAPL"] = Decimal("110")
    clock.advance(hours=1)
    trade(
        session,
        market,
        portfolio,
        history("AAPL"),
        propose("AAPL", "SELL", 4, "Taking some profit"),
        final("Trimmed AAPL."),
    )
    # Long enough for both the week and the month to have ended.
    clock.advance(days=40)


def reviewer(session, market, llm) -> ReviewService:
    return ReviewService(session, market, llm=lambda: llm)


def test_weeks_run_monday_to_sunday_and_months_by_calendar():
    week = week_of(date(2026, 11, 26))  # a Thursday
    assert (week.start, week.end) == (date(2026, 11, 23), date(2026, 11, 29))
    month = month_of(date(2028, 2, 10))
    assert (month.start, month.end) == (date(2028, 2, 1), date(2028, 2, 29))


def test_writes_the_numbers_and_the_story(session, market, provider, clock, portfolio):
    traded_on = eastern_date(clock())
    a_period_of_trading(session, market, provider, clock, portfolio)
    llm = FakeLLM([final("**What happened**\nIt bought AAPL."), final("The month.")])
    reviews = reviewer(session, market, llm)

    written = reviews.write_due(portfolio.id, today=eastern_date(clock()))

    by_type = {r.period_type: r for r in written}
    assert set(by_type) == {WEEK, MONTH}
    week = by_type[WEEK]
    assert (week.period_start, week.period_end) == (
        week_of(traded_on).start,
        week_of(traded_on).end,
    )
    assert week.narrative == "**What happened**\nIt bought AAPL."
    assert week.model_id == "fake-model"

    stats = week.stats
    # 10 bought at 100.05 and 4 sold at 109.945, with 6 left worth 110 each.
    assert stats["start_value"] == 1_000_000
    assert stats["end_value"] == 1_000_099.28
    assert stats["return_pct"] == 0.01
    assert (stats["benchmark"], stats["benchmark_return_pct"]) == ("SPY", 0.0)
    assert [(t["side"], t["symbol"], t["quantity"]) for t in stats["trades"]] == [
        ("BUY", "AAPL", 10),
        ("SELL", "AAPL", 4),
    ]
    assert stats["realized_gain"] == 39.58
    assert (stats["opened"], stats["closed"]) == (["AAPL"], [])
    assert stats["holdings_at_end"] == [{"symbol": "AAPL", "quantity": 6}]
    assert stats["sessions"] == {"completed": 2, "failed": 0, "skipped": 0}
    [rejected] = stats["rejected"]
    assert rejected["symbol"] == "MSFT" and rejected["reason"]

    # The model is given the exact numbers and the trader's own reasons.
    sent = llm.calls[0]["messages"][0]["content"][0]["text"]
    assert "Bought AAPL on momentum." in sent
    assert "AAPL is up 8% this month" in sent
    assert '"realized_gain": 39.58' in sent
    assert "weekly review" in llm.calls[0]["system"] or "monthly review" in llm.calls[0]["system"]

    assert {r.id for r in reviews.list_reviews(portfolio.id)} == {r.id for r in written}


def test_each_review_is_written_once(session, market, provider, clock, portfolio):
    a_period_of_trading(session, market, provider, clock, portfolio)
    llm = FakeLLM()
    reviews = reviewer(session, market, llm)
    today = eastern_date(clock())

    assert len(reviews.write_due(portfolio.id, today)) == 2
    assert reviews.write_due(portfolio.id, today) == []
    assert len(llm.calls) == 2


def test_a_period_is_not_reviewed_until_it_has_ended(session, market, provider, clock, portfolio):
    traded_on = eastern_date(clock())
    a_period_of_trading(session, market, provider, clock, portfolio)
    llm = FakeLLM()

    assert reviewer(session, market, llm).write_due(portfolio.id, week_of(traded_on).start) == []
    assert llm.calls == []


def test_no_activity_means_no_review(session, market, clock, portfolio):
    clock.advance(days=40)
    assert reviewer(session, market, FakeLLM()).write_due(portfolio.id, eastern_date(clock())) == []


def test_a_failed_review_is_not_saved_and_is_retried(session, market, provider, clock, portfolio):
    a_period_of_trading(session, market, provider, clock, portfolio)
    today = eastern_date(clock())
    cut_off = FakeLLM([{"content": [{"text": "It bou"}], "stop": "max_tokens"}])

    with pytest.raises(ReviewError, match="max_tokens"):
        reviewer(session, market, cut_off).write_due(portfolio.id, today)
    assert reviewer(session, market, FakeLLM()).list_reviews(portfolio.id) == []

    assert len(reviewer(session, market, FakeLLM()).write_due(portfolio.id, today)) == 2


def test_stale_market_data_writes_nothing(session, market, provider, clock, portfolio):
    a_period_of_trading(session, market, provider, clock, portfolio)
    provider.fail = True
    llm = FakeLLM()

    with pytest.raises(ReviewError, match="Market data"):
        reviewer(session, market, llm).write_due(portfolio.id, eastern_date(clock()))
    assert llm.calls == []


def test_daily_run_reports_review_failures_without_stopping(
    session, market, provider, clock, portfolio
):
    portfolios = PortfolioService(session)
    portfolios.set_auto_trade(portfolio.id, True)
    idle = portfolios.create_portfolio("Idle", Decimal("1000000"), "ai-trading-v1")
    portfolios.set_auto_trade(idle.id, True)
    a_period_of_trading(session, market, provider, clock, portfolio)
    today = eastern_date(clock())

    broken = FakeLLM(error=RuntimeError("model is down"))
    written, errors = write_reviews(session, reviewer(session, market, broken), today)
    assert written == []
    assert errors == [f"{portfolio.id}: model is down"]

    written, errors = write_reviews(session, reviewer(session, market, FakeLLM()), today)
    assert len(written) == 2 and errors == []


def test_reviews_are_public_to_read(client, visitor):
    pid = client.post(
        "/portfolios", json={"name": "P", "starting_capital": "1000000", "strategy_id": "manual"}
    ).json()["id"]
    assert visitor.get(f"/portfolios/{pid}/reviews").json() == []
    missing = "00000000-0000-0000-0000-000000000000"
    assert visitor.get(f"/portfolios/{missing}/reviews").status_code == 404
