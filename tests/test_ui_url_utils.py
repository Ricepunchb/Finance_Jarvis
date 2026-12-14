"""대시보드 링크 동적 호스트/프로토콜 생성 유틸 단위 테스트."""
from types import SimpleNamespace
from unittest.mock import patch

from ui import url_utils


def test_build_dashboard_url_from_context_url():
    fake_ctx = SimpleNamespace(url="http://idsh640:8500", headers={})
    with patch.object(url_utils.st, "context", fake_ctx):
        assert url_utils.build_dashboard_url(8501) == "http://idsh640:8501"
        assert url_utils.build_dashboard_url(8500) == "http://idsh640:8500"

    fake_https_ctx = SimpleNamespace(url="https://idsh640.tailnet.ts.net:8500/계좌_마스터_허브", headers={})
    with patch.object(url_utils.st, "context", fake_https_ctx):
        assert url_utils.build_dashboard_url(8502) == "https://idsh640.tailnet.ts.net:8502"

    fake_local_ctx = SimpleNamespace(url="http://localhost:8500", headers={})
    with patch.object(url_utils.st, "context", fake_local_ctx):
        assert url_utils.build_dashboard_url(8503) == "http://localhost:8503"


def test_build_dashboard_url_from_headers_fallback():
    fake_ctx = SimpleNamespace(
        url=None,
        headers={"Host": "idsh640:8500", "X-Forwarded-Proto": "https"},
    )
    with patch.object(url_utils.st, "context", fake_ctx):
        assert url_utils.build_dashboard_url(8504) == "https://idsh640:8504"

    fake_xfh_ctx = SimpleNamespace(
        url=None,
        headers={"X-Forwarded-Host": "idsh640.ts.net:8500, proxy.local", "Host": "127.0.0.1:8500"},
    )
    with patch.object(url_utils.st, "context", fake_xfh_ctx):
        assert url_utils.build_dashboard_url(8501) == "http://idsh640.ts.net:8501"


def test_build_dashboard_url_ipv6_and_env_fallback(monkeypatch):
    fake_ipv6_ctx = SimpleNamespace(url="http://[::1]:8500", headers={})
    with patch.object(url_utils.st, "context", fake_ipv6_ctx):
        assert url_utils.build_dashboard_url(8501) == "http://[::1]:8501"

    fake_empty_ctx = SimpleNamespace(url=None, headers={})
    monkeypatch.setenv("JARVIS_PUBLIC_HOST", "idsh640")
    monkeypatch.setenv("JARVIS_PUBLIC_SCHEME", "https")
    with patch.object(url_utils.st, "context", fake_empty_ctx):
        assert url_utils.build_dashboard_url(8502) == "https://idsh640:8502"

    monkeypatch.delenv("JARVIS_PUBLIC_HOST")
    monkeypatch.delenv("JARVIS_PUBLIC_SCHEME")
    with patch.object(url_utils.st, "context", fake_empty_ctx):
        assert url_utils.build_dashboard_url(8500) == "http://localhost:8500"
