# tests/conftest.py
"""글로벌 테스트 설정 및 실제 계좌 오더 방지 안전 가드."""
import asyncio
import pytest
from core import db
from core.config import settings


@pytest.fixture(autouse=True)
def safe_test_environment(monkeypatch, tmp_path):
    """모든 pytest 테스트 실행 시 실계좌 주문 전송, 실제 텔레그램 발송, 활성 .env 프로필 오염, 라이브 Intel DB 오염을 원천 차단한다."""
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "account.db"))
    monkeypatch.setattr(settings, "PROFILE_NAME", "test")
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "IS_MOCK", True)
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "US_CORE_SGOV_ENABLED", False)
    monkeypatch.setattr(settings, "US_MANAGED_ALLOCATION", False)
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", False)
    monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "SHADOW_MODE", True)
    monkeypatch.setattr(settings, "LLM_CREDIT_ALERT_TELEGRAM_ENABLED", False)
    monkeypatch.setattr(settings, "WAR_ROOM_LIVE_FEATURES", [])
    monkeypatch.setattr(settings, "INTEL_DB_PATH", str(tmp_path / "test_intel.db"))


@pytest.fixture
def initialized_account(safe_test_environment):
    """ASGI lifespan을 실행하지 않는 API 테스트용 빈 계좌."""
    asyncio.run(db.init_db())
