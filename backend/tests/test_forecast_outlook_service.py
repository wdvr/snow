"""Tests for the forecast outlook service (aggregation + week strips)."""

from types import SimpleNamespace

from services.forecast_outlook_service import aggregate_outlook, fetch_week_strips


def _hourly_payload() -> dict:
    """Three local days: 2026-02-19 (partial context), 20, 21."""
    times, snowfall, temps, gusts, freeze, codes = [], [], [], [], [], []
    for day in ("2026-02-19", "2026-02-20", "2026-02-21"):
        for h in range(24):
            times.append(f"{day}T{h:02d}:00")
            snow = 0.0
            if day == "2026-02-19" and h >= 16:
                snow = 1.0  # 8 cm into the 20th's overnight window
            if day == "2026-02-20" and h < 8:
                snow = 0.5  # 4 cm more overnight
            if day == "2026-02-20" and 8 <= h < 16:
                snow = 0.25  # 2 cm daytime
            snowfall.append(snow)
            temps.append(-5.0)
            gusts.append(80.0 if (day == "2026-02-20" and h == 13) else 20.0)
            freeze.append(3000.0 if day == "2026-02-20" else 1500.0)
            codes.append(71)
    return {
        "time": times,
        "snowfall": snowfall,
        "temperature_2m": temps,
        "wind_gusts_10m": gusts,
        "freezing_level_height": freeze,
        "weather_code": codes,
    }


class TestAggregateOutlook:
    def test_overnight_daytime_split(self):
        out = aggregate_outlook(_hourly_payload(), days=3)
        assert len(out) == 3
        day = out[1]  # 2026-02-20
        assert day["date"] == "2026-02-20"
        assert day["overnight_cm"] == 12.0  # 8 (prev evening) + 4 (early hours)
        assert day["daytime_cm"] == 2.0
        assert day["total_cm"] == 14.0

    def test_temp_gust_freeze_aggregates(self):
        out = aggregate_outlook(_hourly_payload(), days=3)
        day = out[1]
        assert day["temp_min_c"] == -5.0
        assert day["temp_max_c"] == -5.0
        assert day["gust_max_kmh"] == 80
        assert day["freezing_level_max_m"] == 3000
        assert day["weather_code"] == 71

    def test_empty_payload(self):
        assert aggregate_outlook({}, days=7) == []
        assert aggregate_outlook({"time": []}, days=7) == []

    def test_days_limit(self):
        out = aggregate_outlook(_hourly_payload(), days=2)
        assert len(out) == 2


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _fake_resort(rid: str):
    point = SimpleNamespace(
        level="mid", latitude=39.0, longitude=-106.0, elevation_meters=3000
    )
    return SimpleNamespace(resort_id=rid, elevation_points=[point])


class TestWeekStrips:
    def test_fetch_week_strips_maps_locations(self, monkeypatch):
        payload = [
            {
                "daily": {
                    "time": ["2026-02-20", "2026-02-21"],
                    "snowfall_sum": [5.0, 0.0],
                    "wind_gusts_10m_max": [40.0, 25.0],
                    "temperature_2m_max": [-1.0, 0.0],
                    "temperature_2m_min": [-9.0, -7.0],
                }
            }
        ]

        def fake_request(*args, **kwargs):
            return _FakeResponse(payload)

        monkeypatch.setattr(
            "services.openmeteo_service._request_with_retry", fake_request
        )
        strips = fetch_week_strips([_fake_resort("resort-a")], days=2)
        assert "resort-a" in strips
        days = strips["resort-a"]["days"]
        assert len(days) == 2
        assert days[0]["snowfall_cm"] == 5.0
        assert days[0]["gust_max_kmh"] == 40.0
        assert days[1]["temp_min_c"] == -7.0

    def test_fetch_week_strips_fails_soft(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("network down")

        monkeypatch.setattr(
            "services.openmeteo_service._request_with_retry", boom
        )
        assert fetch_week_strips([_fake_resort("resort-a")], days=2) == {}

    def test_resort_without_point_skipped(self):
        resort = SimpleNamespace(resort_id="nowhere", elevation_points=[])
        assert fetch_week_strips([resort], days=2) == {}
