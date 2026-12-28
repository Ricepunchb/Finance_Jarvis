"""Phase 2 운영 위생 · DB TTL 정리 · 보안/프로필 격리 · 프로필 매니저 검증 테스트."""
import asyncio
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from core import db, profile_manager
from core.config import settings


def test_prune_historical_tables_respects_ttl_and_keeps_recent_batches():
    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            now = time.time()
            old_ts = now - 45 * 86400
            fresh_ts = now - 2 * 86400

            # 25개 배치(앞 22개 오래됨, 뒤 3개 최신) -> 최소 최근 20개 배치는 보존, 앞 5개 배치만 삭제
            batch_ids = []
            for i in range(25):
                ts = old_ts + i if i < 22 else fresh_ts + i
                cur = await conn.execute(
                    "INSERT INTO insight_batches(trigger_type, status, started_at) VALUES('MANUAL', 'DONE', ?)",
                    (ts,),
                )
                bid = int(cur.lastrowid)
                batch_ids.append(bid)
                await conn.execute(
                    "INSERT INTO insight_items(batch_id, kind, title, published_at) VALUES(?, 'news', ?, ?)",
                    (bid, f"item-{i}", ts),
                )

            # us_signal_history 오래된 2건 + 최신 1건
            await conn.execute(
                "INSERT INTO us_signal_history(symbol, ts, price, combined_action, strength) VALUES('AAPL', ?, 200, 'HOLD', 0.1)",
                (old_ts,),
            )
            await conn.execute(
                "INSERT INTO us_signal_history(symbol, ts, price, combined_action, strength) VALUES('MSFT', ?, 400, 'HOLD', 0.2)",
                (old_ts + 1,),
            )
            await conn.execute(
                "INSERT INTO us_signal_history(symbol, ts, price, combined_action, strength) VALUES('NVDA', ?, 130, 'BUY', 0.8)",
                (fresh_ts,),
            )

            # news_cache 오래된 1건 + 최신 1건
            await conn.execute(
                "INSERT INTO news_cache(symbol, source, url, published_at, raw_text, fetched_at) VALUES('005930', 's', 'u-old', ?, 't1', ?)",
                (old_ts, old_ts),
            )
            await conn.execute(
                "INSERT INTO news_cache(symbol, source, url, published_at, raw_text, fetched_at) VALUES('005930', 's', 'u-new', ?, 't2', ?)",
                (fresh_ts, fresh_ts),
            )
            await conn.commit()

            deleted = await db.prune_historical_tables(
                conn,
                insight_days=30,
                us_signal_days=30,
                news_cache_days=30,
                keep_recent_batches=20,
            )
            assert deleted["insight_batches"] == 5
            assert deleted["us_signal_history"] == 2
            assert deleted["news_cache"] == 1

            rem_batches = (await (await conn.execute("SELECT COUNT(*) FROM insight_batches")).fetchone())[0]
            rem_us = (await (await conn.execute("SELECT COUNT(*) FROM us_signal_history")).fetchone())[0]
            rem_news = (await (await conn.execute("SELECT COUNT(*) FROM news_cache")).fetchone())[0]
            assert rem_batches == 20
            assert rem_us == 1
            assert rem_news == 1
        finally:
            await conn.close()

    asyncio.run(_run())


def test_telegram_save_rejects_injection_and_isolates_profile(tmp_path, monkeypatch):
    import api.main as api_main

    # 실제 루트 .env를 건드리지 않도록 임시 파일이 있는 가짜 루트 지정
    fake_api = tmp_path / "api" / "main.py"
    fake_api.parent.mkdir(parents=True, exist_ok=True)
    fake_api.write_text("", encoding="utf-8")

    env_cur = tmp_path / ".env.myprof"
    env_other = tmp_path / ".env.other"
    env_cur.write_text('PROFILE_NAME="myprof"\nTELEGRAM_BOT_TOKEN="old"\n', encoding="utf-8")
    env_other.write_text('PROFILE_NAME="other"\nTELEGRAM_BOT_TOKEN="keep_other"\n', encoding="utf-8")

    monkeypatch.setattr(api_main, "__file__", str(fake_api))
    monkeypatch.setattr(settings, "PROFILE_NAME", "myprof")

    client = TestClient(api_main.app)

    # 개행/따옴표 주입 차단
    bad1 = client.post("/us-market/telegram/save", json={"token": "abc\nINJECT=1", "chat_id": "12345"})
    assert bad1.status_code == 400
    bad2 = client.post("/us-market/telegram/save", json={"token": 'abc"def', "chat_id": "12345"})
    assert bad2.status_code == 400

    # 정상 저장은 현재 프로필(.env.myprof)만 원자적으로 갱신하고 타 프로필(.env.other)은 불변
    ok = client.post("/us-market/telegram/save", json={"token": "123:tok", "chat_id": "999888"})
    assert ok.status_code == 200
    assert ok.json()["saved_file"] == ".env.myprof"
    assert 'TELEGRAM_BOT_TOKEN="123:tok"' in env_cur.read_text(encoding="utf-8")
    assert 'TELEGRAM_CHAT_ID="999888"' in env_cur.read_text(encoding="utf-8")
    assert env_other.read_text(encoding="utf-8") == 'PROFILE_NAME="other"\nTELEGRAM_BOT_TOKEN="keep_other"\n'


def test_profile_manager_start_profile_checks_engine_start_status(monkeypatch):
    monkeypatch.setattr(profile_manager, "start_component", lambda name, comp: (True, "started"))
    monkeypatch.setattr(profile_manager, "parse_env_file", lambda path: {"api_port": 8899})
    monkeypatch.setattr(profile_manager, "query_api_status", lambda port: {"manual_resume_required": False})
    monkeypatch.setattr(profile_manager.time, "sleep", lambda s: None)

    fake_resp = MagicMock()
    fake_resp.status_code = 400
    fake_resp.json.return_value = {"detail": "실전 리스크 동의 누락"}
    fake_resp.text = "실전 리스크 동의 누락"
    monkeypatch.setattr(profile_manager.requests, "post", lambda *a, **kw: fake_resp)

    ok, msg = profile_manager.start_profile("real", auto_start_trading=True)
    assert ok is True
    assert "자동 활성화되었습니다" not in msg
    assert "HTTP 400" in msg
    assert "실전 리스크 동의 누락" in msg
