import asyncio

from core.intel import db as intel_db
from core.war_room import db as war_db
from core.war_room.collectors import calendar_feed, market_macro, michigan


def test_fred_monthly_releases_use_consecutive_months():
    rows = {
        "PPIFIS": [("2026-09-01", 159.792), ("2026-10-01", 159.931), ("2026-11-01", 159.731)],
        "PPIFES": [("2026-09-01", 156.315), ("2026-10-01", 156.299), ("2026-11-01", 156.991)],
        "RSFSXMV": [("2026-09-01", 607336), ("2026-11-01", 611045)],
        "GACDFSA066MSFRBPHI": [("2026-11-01", 6.3), ("2026-12-01", 2.3)],
    }
    points = {p.series_id: p for p in market_macro._build_fred_metric_points(rows, "fred_api")}
    assert (points["FRED_US_PPI_MOM"].value, points["FRED_US_PPI_MOM"].prev_value) == (-0.1, 0.1)
    assert (points["FRED_US_CORE_PPI_MOM"].value, points["FRED_US_CORE_PPI_MOM"].prev_value) == (0.4, 0.0)
    assert points["FRED_US_PHILLY_FED"].value == 2.3
    assert "FRED_US_CORE_RETAIL_MOM" not in points


def test_michigan_keeps_observation_dates_per_survey_horizon():
    points = michigan._parse_michigan_inflation(
        "Month,YYYY,PX_MD,PX5_MD\nDecember,2026,3.5,\nOctober,2026,4.7,3.5\nNovember,2026,3.7,3.3\n"
    )
    assert [(p.series_id, p.as_of_date, p.value, p.prev_value) for p in points] == [
        ("UMICH_INFLATION_1Y", "2026-12-01", 3.5, 3.7),
        ("UMICH_INFLATION_5_10Y", "2026-11-01", 3.3, 3.5),
    ]


def test_fred_csv_recovers_a_single_missing_api_series(monkeypatch):
    ids = {"PPIFIS", "PPIFES"}
    specs = [spec for spec in market_macro.FRED_SERIES_SPECS if spec["fred_id"] in ids]
    observations = [("2026-10-01", 100), ("2026-11-01", 101)]
    csv_calls = []

    async def from_api(_session, fred_id, _key):
        return observations if fred_id == "PPIFIS" else []

    async def from_csv(_session, fred_id):
        csv_calls.append(fred_id)
        return observations

    monkeypatch.setattr(market_macro, "FRED_SERIES_SPECS", specs)
    monkeypatch.setattr(market_macro, "resolve_war_room_api_key", lambda _: "test-key")
    monkeypatch.setattr(market_macro, "_fetch_fred_series_official_json", from_api)
    monkeypatch.setattr(market_macro, "_fetch_fred_series_public_csv", from_csv)
    points = asyncio.run(market_macro._collect_fred_via_mode("api"))

    assert csv_calls == ["PPIFES"]
    assert {point.series_id: point.source for point in points} == {
        "FRED_US_PPI_MOM": "fred_api", "FRED_US_CORE_PPI_MOM": "fred_csv",
    }


def test_finnhub_preserves_zero_and_distinguishes_release_variants(monkeypatch, tmp_path):
    month = "United States - Producer Price Index (MoM)"
    year = "United States - Producer Price Index (YoY)"
    release = {"time": "2026-12-15 13:30:00", "country": "US", "impact": "medium"}

    class CalendarResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def json(self, **_):
            return {"economicCalendar": [
                {**release, "event": month, "actual": 0, "prev": 0},
                {**release, "event": year, "actual": 5.7, "estimate": 5.8},
                {**release, "event": "Untracked medium event"},
            ]}

    class CalendarSession(CalendarResponse):
        def get(self, *_args, **_kwargs):
            return CalendarResponse()

    monkeypatch.setattr(calendar_feed, "resolve_war_room_api_key", lambda _: "test-key")
    monkeypatch.setattr(calendar_feed.aiohttp, "ClientSession", CalendarSession)

    async def check():
        events = await calendar_feed._collect_finnhub_macro_calendar()
        assert len(events) == 2
        assert events[0]["event_key"] != events[1]["event_key"]
        assert events[0]["legacy_event_key"] == events[1]["legacy_event_key"]
        assert events[0]["importance"] == "MEDIUM"

        db_path = str(tmp_path / "intel.db")
        await war_db.init_war_room_db(db_path)
        conn = await intel_db.get_intel_connection(db_path)
        try:
            legacy = {**events[0], "event_key": events[0]["legacy_event_key"], "consensus_value": "0.2"}
            await war_db.upsert_calendar_events(conn, [legacy])
            await war_db.upsert_calendar_events(conn, events)
            await war_db.upsert_calendar_events(conn, events)
            saved = {row["title"]: row for row in await war_db.list_calendar_events(conn)}
            assert len(saved) == 2
            assert saved[f"[US] {month}"]["consensus_value"] == "0.2"
            assert saved[f"[US] {month}"]["actual_value"] == "0"
            assert saved[f"[US] {year}"]["actual_value"] == "5.7"
        finally:
            await conn.close()

    asyncio.run(check())
