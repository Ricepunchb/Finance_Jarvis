import asyncio
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
import time

import pytest
from pydantic import ValidationError

from core.config import settings, Settings
from core.war_room.policy import compute_war_room_policy, feature_modes, log_war_room_shadow_event
from core.war_room.review import audit_shadow, discovery_notes, load_review, read_only, review_weights


def policy(**kwargs):
    now = time.time()
    return compute_war_room_policy(
        {"id": 12, "created_at": now, "defcon_level": 3, "current_regime": "REFLATION",
         "predicted_regime": "GOLDILOCKS", "transition_probability": .51},
        recent_shocks=[{"verdict": "STRUCTURAL_SHOCK", "published_at": now-10,
                        "affected_symbols": ["ABC", "HELD"], "title": "shock"}],
        now_ts=now, **kwargs)


def test_review_independent_of_trading_and_no_input_mutation(monkeypatch):
    monkeypatch.setattr(settings, "WAR_ROOM_ENABLED", True)
    monkeypatch.setattr(settings, "WAR_ROOM_FEATURE_MODES", {"gross_cap": "off", "discovery_tilt": "off"})
    monkeypatch.setattr(settings, "WAR_ROOM_EXPOSURE_ALERT_ENABLED", True)
    monkeypatch.setattr(settings, "WAR_ROOM_HOLDINGS_ALERT_ENABLED", True)
    monkeypatch.setattr(settings, "WAR_ROOM_DISCOVERY_NOTES_ENABLED", True)
    p = policy(integration_mode="guarded", review_only=True)
    assert p.is_shadow and not p.is_active_mode2 and not p.is_active_mode3
    proposed = {"ABC": .90, "SGOV": .10}
    entries = [{"symbol": "ABC", "name": "전력", "score": .4, "thesis": ["old"]}]
    original = deepcopy((proposed, entries))
    data = review_weights(p, proposed, {}, {"HELD"}, prior={"ABC": .7})
    assert "70.0% → 90.0%" in data["summary"]
    assert len(data["warnings"]) == 3
    assert "ABC" in discovery_notes(p, entries)
    assert (proposed, entries) == original
    monkeypatch.setattr(settings, "WAR_ROOM_HOLDINGS_ALERT_ENABLED", False)
    assert len(review_weights(p, proposed, {}, {"HELD"})["warnings"]) == 1
    monkeypatch.setattr(settings, "WAR_ROOM_DISCOVERY_NOTES_ENABLED", False)
    assert not discovery_notes(p, entries)
    p.is_stale = True
    assert not review_weights(p, proposed, {}, {"HELD"})


def test_shadow_switches_can_only_disable(monkeypatch):
    for bad in ({"sizing": "live"}, {"typo": "shadow"}):
        with pytest.raises(ValidationError):
            Settings(WAR_ROOM_FEATURE_MODES=bad)
    monkeypatch.setattr(settings, "WAR_ROOM_FEATURE_MODES", {"shock_veto": "off", "gross_cap": "off"})
    p = policy(integration_mode="shadow")
    assert not p.is_active_mode2 and not p.is_active_mode3
    assert not p.is_symbol_buy_vetoed("ABC")[0]
    assert p.gross_equity_cap == 1 and p.buy_size_mult == .8
    assert p.discovery_sector_tilts and p.macro_context_text
    assert "live" not in feature_modes("shadow").values()
    assert set(feature_modes("advisory").values()) == {"off"}
    monkeypatch.setattr(settings, "WAR_ROOM_FEATURE_MODES", {k: "off" for k in feature_modes("shadow")})
    p = policy(integration_mode="shadow")
    assert p.buy_size_mult == 1 and not p.discovery_sector_tilts and not p.macro_context_text
    assert not asyncio.run(log_war_room_shadow_event(
        profile="real", integration_mode="shadow", stage="MODE3_EXIT", rule_name="BULL_EXIT_RATIO_HOLD",
        market="KR", symbol="ABC", baseline_action="50%", war_room_action="40%", ref_price=123))


def test_account_filter_and_no_op(monkeypatch):
    monkeypatch.setattr(settings, "PROFILE_NAME", "real")
    with closing(sqlite3.connect(settings.DB_PATH)) as db:
        db.executescript("""
            CREATE TABLE decision_log(symbol,ts,action,reason,intent_id);
            CREATE TABLE fills(intent_id,qty);
            INSERT INTO decision_log VALUES ('A',100,'BUY','buy',1),('B',100,'NO_OP','zero',NULL);
            INSERT INTO fills VALUES (1,2);
        """)
    rows = [dict(profile="real", symbol=s, created_at=100, rule_name="HYPE_THRESHOLD_OR_SIZE",
                 baseline_action="BUY 2주", war_room_action="BUY 1주", eval_status="PENDING") for s in "AB"]
    rows.extend([dict(rows[0], profile="isa"), dict(rows[0], war_room_action="BUY 2주 (other)"),
                 dict(rows[0], rule_name="PRE_EVENT_STANDDOWN")])
    output = audit_shadow(rows)
    assert len(output) == 4
    assert [bool(e["exclusion"]) for e in output] == [False, True, True, True]
    assert "exclusion" not in rows[0]
    with closing(read_only(settings.DB_PATH)) as db:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("INSERT INTO fills VALUES (2,1)")


def test_snapshot_renders_only_when_fresh(monkeypatch, initialized_account):
    from core.war_room import db as wr_db
    from core.intel import db as intel_db
    monkeypatch.setattr(settings, "WAR_ROOM_REVIEW_ENABLED", True)
    monkeypatch.setattr(settings, "WAR_ROOM_ENABLED", True)
    monkeypatch.setattr(settings, "WAR_ROOM_STALE_MAX_HOURS", 48)
    async def seed():
        await wr_db.init_war_room_db()
        conn = await intel_db.get_intel_connection()
        try:
            await wr_db.save_briefing(conn, {"defcon_level": 3, "created_at": time.time()})
        finally:
            await conn.close()
    asyncio.run(seed())
    with closing(sqlite3.connect(settings.DB_PATH)) as db:
        db.execute("""INSERT INTO rebalance_events(trigger_type,autonomy_mode,status,created_at,
                      prior_snapshot_json,proposed_snapshot_json) VALUES ('TEST','manual','PROPOSED',1,'{}',?)""",
                   (json.dumps({"weights": {"ABC": .2}}),))
        db.commit()
    assert "DEFCON 3" in load_review()["proposal"]["summary"]
    assert "unavailable" in load_review(time.time()+49*3600)
    monkeypatch.setattr(settings, "WAR_ROOM_ENABLED", False)
    assert load_review() == {}


def test_selective_live_features_validation_and_isolation(monkeypatch):
    valid = Settings(WAR_ROOM_LIVE_FEATURES=["event", "sizing"])
    assert valid.WAR_ROOM_LIVE_FEATURES == ["event", "sizing"]
    for bad in (["shock_veto"], ["kr_exit"], ["typo"]):
        with pytest.raises(ValidationError):
            Settings(WAR_ROOM_LIVE_FEATURES=bad)
    with pytest.raises(ValidationError):
        Settings(WAR_ROOM_FEATURE_MODES={"sizing": "live"})

    monkeypatch.setattr(settings, "WAR_ROOM_LIVE_FEATURES", ["event", "sizing"])
    modes = feature_modes("shadow")
    assert modes["event"] == "live"
    assert modes["sizing"] == "live"
    assert modes["shock_veto"] == "shadow"
    assert modes["panic_accel"] == "shadow"
    assert modes["kr_exit"] == "shadow"
    assert "live" not in feature_modes("shadow", allow_live_overrides=False).values()

    p_review = policy(integration_mode="shadow", review_only=True)
    assert "live" not in p_review.modes.values()
    assert not p_review.is_feature_live("event")
    assert not p_review.is_feature_live("sizing")
