# tests/test_gemini_provider_routing.py
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from google.genai import errors as genai_errors

from core.config import settings
from core.intel.usage_tracker import UsageTracker
from core.llm.base import ModelTier
from core.llm.gemini_provider import GeminiProvider


class _DummyResponse:
    def __init__(self, parsed, prompt_tokens=100, output_tokens=50):
        self.parsed = parsed
        self.usage_metadata = SimpleNamespace(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            thoughts_token_count=0,
            total_token_count=prompt_tokens + output_tokens,
        )


def test_402_credit_exhausted_fails_immediately_without_retry(tmp_path, monkeypatch):
    """402 RESOURCE_EXHAUSTED 발생 시 429 재시도(14초 대기) 없이 1회 호출 후 즉시 폴백되는지 검증."""
    async def _run():
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(settings, "GEMINI_FAST_MODEL", "gemini-3.5-flash-lite")
        monkeypatch.setattr(settings, "GEMINI_FAST_FALLBACK_MODEL", "gemini-3.6-flash")

        tracker = UsageTracker(db_path=str(tmp_path / "intel.db"), weekly_cost_usd_limit=1.50)
        provider = GeminiProvider(usage_tracker=tracker)

        call_count = 0

        async def _fake_generate_content(**kwargs):
            nonlocal call_count
            call_count += 1
            raise genai_errors.ClientError(
                402,
                {"error": {"code": 402, "message": "Your prepayment credits are depleted.", "status": "RESOURCE_EXHAUSTED"}},
            )

        provider._client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate_content))
        )

        t0 = time.perf_counter()
        res = await provider.analyze_news("NVDA", "Test title", "Test summary")
        elapsed = time.perf_counter() - t0

        assert res["direction"] == "HOLD"
        assert res["strength"] == 0.0
        assert call_count == 1  # 재시도 0회, 백업 모델 전환 0회
        assert elapsed < 1.0

    asyncio.run(_run())


def test_tier_model_routing_and_usage_recording(tmp_path, monkeypatch):
    """뉴스 분석은 gemini-3.5-flash-lite(FAST), 리밸런싱은 gemini-4-hydrogen(SMART)으로 라우팅되는지 검증."""
    async def _run():
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(settings, "GEMINI_FAST_MODEL", "gemini-3.5-flash-lite")
        monkeypatch.setattr(settings, "GEMINI_SMART_MODEL", "gemini-4-hydrogen")

        tracker = UsageTracker(db_path=str(tmp_path / "intel.db"), weekly_cost_usd_limit=1.50)
        provider = GeminiProvider(usage_tracker=tracker)

        called_models = []

        async def _fake_generate_content(*, model, contents, config):
            called_models.append(model)
            schema = config.response_schema
            if schema.__name__ == "_NewsSentimentSchema":
                parsed = schema(direction="BUY", strength=0.7, reasoning="호실적")
            else:
                parsed = schema(
                    adds=[],
                    removes=[],
                    weights=[{"symbol": "005930", "weight": 0.5}],
                    rationale="유지",
                )
            return _DummyResponse(parsed, prompt_tokens=200, output_tokens=80)

        provider._client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate_content))
        )

        # 1. 뉴스 분석 -> FAST 티어
        news_res = await provider.analyze_news("005930", "삼성전자 실적 서프라이즈", "영업이익 급증")
        assert news_res["direction"] == "BUY"

        # 2. 포트폴리오 리밸런싱 -> SMART 티어
        reb_res = await provider.propose_portfolio_changes(
            current_positions=[{"symbol": "005930", "weight": 0.5, "qty": 10, "avg_price": 70000}],
            current_signals={},
            candidate_pool=[],
            macro_context=None,
            max_symbols=10,
            min_weight=0.03,
            max_weight=0.60,
        )
        assert reb_res["degraded"] is False

        assert called_models == ["gemini-3.5-flash-lite", "gemini-4-hydrogen"]

        summary = await tracker.get_daily_summary(days=1)
        assert summary["daily"][0]["calls"] == 2
        assert summary["daily"][0]["total_tokens"] == 560

    asyncio.run(_run())


def test_429_monthly_spending_cap_fails_immediately_without_retry(tmp_path, monkeypatch):
    """429 monthly spending cap 에러도 402와 동일하게 재시도 없이 즉시 폴백되는지 검증."""
    async def _run():
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
        tracker = UsageTracker(db_path=str(tmp_path / "intel.db"), weekly_cost_usd_limit=1.50)
        provider = GeminiProvider(usage_tracker=tracker)

        call_count = 0

        async def _fake_generate_content(**kwargs):
            nonlocal call_count
            call_count += 1
            raise genai_errors.ClientError(
                429,
                {
                    "error": {
                        "code": 429,
                        "message": "Your project has exceeded its monthly spending cap. billing#project-spend-caps",
                        "status": "RESOURCE_EXHAUSTED",
                    }
                },
            )

        provider._client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate_content))
        )

        t0 = time.perf_counter()
        res = await provider.analyze_news("GOOGL", "Test", "Summary")
        assert res["direction"] == "HOLD"
        assert call_count == 1
        assert (time.perf_counter() - t0) < 1.0

    asyncio.run(_run())


def test_us_surprise_tier1_filter_skips_gemini_below_threshold():
    """Tier 1 Open-Jev 1차 점수가 75 미만이면 Gemini _generate를 0회 호출하고 즉시 반환하는지 검증."""
    from core.us_market.surprise import NewsArticle, NewsCluster, analyze_news_surprise

    async def _run():
        gemini_calls = 0

        class _StubRouter:
            async def score_news_surprise(self, symbol, title, summary):
                return 25, "중립", 0.85

            async def _generate(self, *args, **kwargs):
                nonlocal gemini_calls
                gemini_calls += 1
                raise AssertionError("75점 미만에서 Gemini가 호출되면 안 됨")

        art = NewsArticle(symbol="NVDA", title="Routine market wrap", summary="Quiet day")
        cl = NewsCluster(cluster_id="c1", symbol="NVDA", anchor=art, articles=[art], sources=["Reuters"])

        res = await analyze_news_surprise(cl, llm_provider=_StubRouter(), summary_threshold=75)
        assert res.surprise_score == 25
        assert res.impact_type == "중립"
        assert gemini_calls == 0

    asyncio.run(_run())


def test_402_credit_exhausted_sends_telegram_alert_with_shared_db_cooldown(tmp_path, monkeypatch):
    """402 크레딧 소진 시 텔레그램 경보가 1회 발송되고, 메모리·공유 DB 쿨다운으로 중복 발송이 차단되는지 검증."""
    from core.us_market import notifier

    async def _run():
        db_file = str(tmp_path / "intel_alert.db")
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(settings, "LLM_CREDIT_ALERT_TELEGRAM_ENABLED", True)
        monkeypatch.setattr(settings, "LLM_CREDIT_ALERT_COOLDOWN_SEC", 21600)
        monkeypatch.setattr(notifier, "_LAST_LLM_CREDIT_ALERT_SENT", {})
        monkeypatch.setattr(notifier, "get_telegram_config", lambda: ("bot-token", "chat-123"))

        sent_messages = []

        def _fake_send(token, chat_id, text, parse_mode="", timeout=10):
            sent_messages.append((token, chat_id, text))
            return True, "ok"

        monkeypatch.setattr(notifier, "send_telegram_message_with_result", _fake_send)

        tracker = UsageTracker(db_path=db_file, weekly_cost_usd_limit=1.50)
        provider = GeminiProvider(usage_tracker=tracker)

        async def _fake_generate_content(**kwargs):
            raise genai_errors.ClientError(
                402,
                {"error": {"code": 402, "message": "Your prepayment credits are depleted.", "status": "RESOURCE_EXHAUSTED"}},
            )

        provider._client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate_content))
        )

        # 1차 호출: 텔레그램 경보 1회 발송
        await provider.analyze_news("NVDA", "Test 1", "Summary 1")
        assert len(sent_messages) == 1
        assert "크레딧 소진 (402)" in sent_messages[0][2]

        # 2차 호출(동일 프로세스): 메모리 쿨다운으로 발송 생략
        await provider.analyze_news("NVDA", "Test 2", "Summary 2")
        assert len(sent_messages) == 1

        # 3차 호출(메모리 초기화 = 다른 데몬 프로세스 시뮬레이션): 공유 DB 쿨다운으로 발송 생략
        notifier._LAST_LLM_CREDIT_ALERT_SENT.clear()
        await provider.analyze_news("NVDA", "Test 3", "Summary 3")
        assert len(sent_messages) == 1

    asyncio.run(_run())


def test_budget_exceeded_sends_telegram_alert(tmp_path, monkeypatch):
    """주간 예산 서킷브레이커 발동 시 budget_exceeded 텔레그램 경보가 1회 발송되는지 검증."""
    from core.us_market import notifier

    async def _run():
        db_file = str(tmp_path / "intel_budget.db")
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(settings, "LLM_CREDIT_ALERT_TELEGRAM_ENABLED", True)
        monkeypatch.setattr(settings, "LLM_CREDIT_ALERT_COOLDOWN_SEC", 21600)
        monkeypatch.setattr(notifier, "_LAST_LLM_CREDIT_ALERT_SENT", {})
        monkeypatch.setattr(notifier, "get_telegram_config", lambda: ("bot-token", "chat-123"))

        sent_messages = []
        monkeypatch.setattr(
            notifier,
            "send_telegram_message_with_result",
            lambda token, chat_id, text, parse_mode="", timeout=10: (sent_messages.append(text) or True, "ok"),
        )

        tracker = UsageTracker(db_path=db_file, weekly_cost_usd_limit=0.01)
        await tracker.record(
            task_type="rebalance",
            tier="smart",
            provider="gemini",
            model="gemini-4-hydrogen",
            prompt_tokens=100_000,
            output_tokens=10_000,
            status="ok",
        )
        provider = GeminiProvider(usage_tracker=tracker)

        res = await provider.analyze_news("005930", "Test", "Summary")
        assert res["direction"] == "HOLD"
        assert len(sent_messages) == 1
        assert "예산 서킷브레이커" in sent_messages[0]

    asyncio.run(_run())


def test_fetch_latest_us_news_clears_yfinance_cache(monkeypatch):
    """fetch_latest_us_news 호출 시 yfinance YfData.cache_get.cache_clear가 실행되는지 검증."""
    import yfinance as yf
    from yfinance.data import YfData
    from core.us_market.surprise import fetch_latest_us_news

    cleared = []

    class _FakeCacheGet:
        def cache_clear(self):
            cleared.append(True)

    monkeypatch.setattr(YfData(), "cache_get", _FakeCacheGet())

    class _FakeSearch:
        def __init__(self, sym, news_count=8):
            self.news = [
                {"title": "Fresh NVDA headline", "summary": "Summary", "link": "https://example.com/1", "providerPublishTime": 1796970000}
            ]

    monkeypatch.setattr(yf, "Search", _FakeSearch)
    arts = fetch_latest_us_news("NVDA", count=8)
    assert len(cleared) == 1
    assert len(arts) == 1
    assert arts[0].title == "Fresh NVDA headline"


