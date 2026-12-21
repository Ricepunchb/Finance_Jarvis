import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.profile_manager import (
    _engine_run_cmd,
    _front_run_cmd,
    get_active_profile,
    get_all_profiles_info,
    parse_env_file,
    set_active_profile,
    switch_profile,
)


def test_parse_env_file():
    with tempfile.TemporaryDirectory() as tmpdir:
        env_path = Path(tmpdir) / ".env.testprof"
        env_path.write_text(
            """
PROFILE_NAME="testprof"
PROFILE_DISPLAY_NAME="테스트 프로필"
API_PORT=9900
FRONT_PORT=9500
KIS_ACCOUNT_NO="12345678-01"
IS_MOCK=False
DOMESTIC_ONLY=True
BROKER=meritz
SHADOW_MODE=True
            """.strip(),
            encoding="utf-8",
        )

        meta = parse_env_file(env_path)
        assert meta["name"] == "testprof"
        assert meta["display_name"] == "테스트 프로필"
        assert meta["api_port"] == 9900
        assert meta["front_port"] == 9500
        assert meta["account_no"] == "12345678-01"
        assert meta["is_mock"] is False
        assert meta["domestic_only"] is True
        assert meta["broker"] == "meritz"
        assert meta["shadow_mode"] is True


def test_get_all_profiles_info(tmp_path, monkeypatch):
    monkeypatch.setattr("core.profile_manager.ROOT", tmp_path)
    for name in ("isa", "mock", "real", "meritz"):
        (tmp_path / f".env.{name}").write_text(f"PROFILE_NAME={name}\n", encoding="utf-8")
    profiles = get_all_profiles_info()
    assert isinstance(profiles, list)
    assert len(profiles) >= 4  # isa, mock, real, meritz
    names = [p["name"] for p in profiles]
    assert "isa" in names
    assert "mock" in names
    assert "real" in names
    assert "meritz" in names

    isa_prof = next(p for p in profiles if p["name"] == "isa")
    assert isa_prof["api_port"] == 8800
    assert isa_prof["front_port"] == 8501
    assert "status_desc" in isa_prof
    assert "status_code" in isa_prof

    meritz_prof = next(p for p in profiles if p["name"] == "meritz")
    assert meritz_prof["api_port"] == 8803
    assert meritz_prof["front_port"] == 8504
    assert meritz_prof["broker"] == "meritz"


def test_set_and_switch_profile():
    with patch("core.profile_manager.ACTIVE_PROFILE_FILE") as mock_active_file:
        with tempfile.NamedTemporaryFile(delete=False) as f:
            temp_path = Path(f.name)
        try:
            with patch("core.profile_manager.ACTIVE_PROFILE_FILE", temp_path):
                set_active_profile("mock")
                assert temp_path.read_text(encoding="utf-8").strip() == "mock"
                assert get_active_profile() == "mock"

                set_active_profile("isa")
                assert temp_path.read_text(encoding="utf-8").strip() == "isa"
                assert get_active_profile() == "isa"
        finally:
            if temp_path.exists():
                temp_path.unlink()


def test_front_run_cmd_default_and_override(monkeypatch):
    monkeypatch.delenv("JARVIS_FRONT_ADDRESS", raising=False)
    cmd_isa = _front_run_cmd(8501, profile_name="isa")
    assert "JARVIS_PROFILE=isa " in cmd_isa
    assert "--server.port 8501" in cmd_isa
    assert "--server.address 127.0.0.1" in cmd_isa

    cmd_master = _front_run_cmd(8500)
    assert "JARVIS_PROFILE=" not in cmd_master
    assert "--server.port 8500" in cmd_master
    assert "--server.address 127.0.0.1" in cmd_master

    monkeypatch.setenv("JARVIS_FRONT_ADDRESS", "0.0.0.0")
    cmd_override = _front_run_cmd(8502, profile_name="real")
    assert "--server.address 0.0.0.0" in cmd_override


def test_engine_run_cmd_reload_separation_and_host(monkeypatch):
    monkeypatch.delenv("JARVIS_API_HOST", raising=False)
    monkeypatch.delenv("JARVIS_ENGINE_RELOAD", raising=False)

    # 실전 프로필: --reload 미포함, 127.0.0.1 고정
    cmd_live = _engine_run_cmd(8800, profile_name="isa", is_mock=False)
    assert "JARVIS_PROFILE=isa " in cmd_live
    assert "--host 127.0.0.1" in cmd_live
    assert "--port 8800" in cmd_live
    assert "--reload" not in cmd_live

    # 모의 프로필: 기본 --reload 포함
    cmd_mock = _engine_run_cmd(8802, profile_name="mock", is_mock=True)
    assert "--host 127.0.0.1" in cmd_mock
    assert "--port 8802" in cmd_mock
    assert "--reload" in cmd_mock

    # 환경변수 강제 오버라이드
    monkeypatch.setenv("JARVIS_ENGINE_RELOAD", "true")
    monkeypatch.setenv("JARVIS_API_HOST", "0.0.0.0")
    cmd_forced_on = _engine_run_cmd(8801, profile_name="real", is_mock=False)
    assert "--host 0.0.0.0" in cmd_forced_on
    assert "--reload" in cmd_forced_on

    monkeypatch.setenv("JARVIS_ENGINE_RELOAD", "false")
    cmd_forced_off = _engine_run_cmd(8802, profile_name="mock", is_mock=True)
    assert "--reload" not in cmd_forced_off

