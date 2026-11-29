"""Tests for the ride report service (surface + verdict + alerts)."""

from models.weather import SnowQuality, WeatherCondition
from services.ride_report_service import (
    build_alerts,
    build_ride_report,
    build_verdict,
    classify_surface,
)


def _make_condition(**kwargs) -> WeatherCondition:
    defaults = {
        "resort_id": "test-resort",
        "elevation_level": "mid",
        "timestamp": "2026-02-20T12:00:00Z",
        "current_temp_celsius": -5.0,
        "min_temp_celsius": -10.0,
        "max_temp_celsius": -2.0,
        "snowfall_24h_cm": 0.0,
        "snowfall_48h_cm": 0.0,
        "snowfall_72h_cm": 0.0,
        "snow_quality": SnowQuality.DECENT,
        "data_source": "test",
        "source_confidence": "medium",
    }
    defaults.update(kwargs)
    return WeatherCondition(**defaults)


class TestClassifySurface:
    def test_fresh_cold_snow_is_powder(self):
        cond = _make_condition(
            snow_quality=SnowQuality.POWDER_DAY,
            snowfall_after_freeze_cm=15.0,
            snowfall_24h_cm=18.0,
            max_temp_celsius=-6.0,
            last_freeze_thaw_hours_ago=200.0,
        )
        assert classify_surface(cond)["key"] == "powder"

    def test_moderate_fresh_is_packed_powder(self):
        cond = _make_condition(
            snow_quality=SnowQuality.GREAT,
            snowfall_after_freeze_cm=5.0,
            snowfall_24h_cm=6.0,
            max_temp_celsius=-3.0,
        )
        assert classify_surface(cond)["key"] == "packed_powder"

    def test_recent_freeze_thaw_no_fresh_is_icy(self):
        cond = _make_condition(
            snow_quality=SnowQuality.BAD,
            snowfall_after_freeze_cm=0.0,
            snowfall_24h_cm=0.0,
            last_freeze_thaw_hours_ago=10.0,
            max_temp_celsius=-4.0,
        )
        assert classify_surface(cond)["key"] == "icy"

    def test_old_freeze_thaw_is_granular(self):
        cond = _make_condition(
            snow_quality=SnowQuality.MEDIOCRE,
            snowfall_after_freeze_cm=0.5,
            snowfall_24h_cm=0.5,
            last_freeze_thaw_hours_ago=72.0,
            max_temp_celsius=-1.0,
        )
        assert classify_surface(cond)["key"] == "granular"

    def test_warming_is_wet(self):
        cond = _make_condition(
            snow_quality=SnowQuality.POOR,
            currently_warming=True,
            current_temp_celsius=6.0,
            max_temp_celsius=8.0,
            snowfall_after_freeze_cm=0.0,
        )
        assert classify_surface(cond)["key"] == "wet"

    def test_quiet_cold_day_is_packed(self):
        cond = _make_condition(
            snow_quality=SnowQuality.DECENT,
            snowfall_after_freeze_cm=0.0,
            last_freeze_thaw_hours_ago=None,
            hours_since_last_snowfall=60.0,
            max_temp_celsius=-3.0,
        )
        assert classify_surface(cond)["key"] == "packed"

    def test_out_of_season_is_unknown(self):
        cond = _make_condition(snow_quality=SnowQuality.OUT_OF_SEASON)
        surface = classify_surface(cond)
        assert surface["key"] == "unknown"
        assert 0.0 <= surface["position"] <= 1.0

    def test_positions_ordered(self):
        # Powder must sit left of icy/wet on the UI scale.
        powder = _make_condition(
            snowfall_after_freeze_cm=20.0, max_temp_celsius=-8.0,
            snow_quality=SnowQuality.POWDER_DAY,
        )
        icy = _make_condition(
            snowfall_after_freeze_cm=0.0, last_freeze_thaw_hours_ago=5.0,
            snow_quality=SnowQuality.BAD, max_temp_celsius=-4.0,
        )
        assert classify_surface(powder)["position"] < classify_surface(icy)["position"]


class TestVerdict:
    def test_powder_verdict_mentions_fresh(self):
        cond = _make_condition(
            snow_quality=SnowQuality.POWDER_DAY,
            snowfall_after_freeze_cm=15.0,
            snowfall_24h_cm=18.0,
            max_temp_celsius=-6.0,
            last_freeze_thaw_hours_ago=200.0,
        )
        verdict = build_verdict(cond, "powder")
        assert "Powder" in verdict
        assert "thaw-freeze" in verdict

    def test_icy_verdict_mentions_refreeze(self):
        cond = _make_condition(
            snow_quality=SnowQuality.BAD,
            last_freeze_thaw_hours_ago=10.0,
            hours_since_last_snowfall=100.0,
            max_temp_celsius=-4.0,
        )
        verdict = build_verdict(cond, "icy")
        assert "Icy" in verdict
        assert "No new snow" in verdict

    def test_forecast_refresh_mentioned(self):
        cond = _make_condition(
            snow_quality=SnowQuality.DECENT,
            predicted_snow_24h_cm=12.0,
            hours_since_last_snowfall=60.0,
        )
        verdict = build_verdict(cond, "packed")
        assert "forecast in the next 24 hours" in verdict

    def test_report_shape(self):
        cond = _make_condition(
            snow_quality=SnowQuality.GREAT,
            snowfall_after_freeze_cm=6.0,
            snowfall_24h_cm=7.0,
            max_temp_celsius=-2.0,
            snow_depth_cm=120.0,
        )
        report = build_ride_report(cond)
        assert report["surface"]["key"] == "packed_powder"
        assert report["verdict"]
        assert report["factors"]["snow_depth_cm"] == 120.0
        assert report["elevation_level"] == "mid"


class TestAlerts:
    def test_wind_alert_is_weather_phrased(self):
        cond = _make_condition(wind_gust_kmh=85.0)
        alerts = build_alerts(cond, [])
        assert any(a["kind"] == "wind" for a in alerts)
        text = next(a["text"] for a in alerts if a["kind"] == "wind")
        assert "in the forecast" in text
        assert "may be affected" in text
        # Never a status claim.
        assert "closed" not in text.lower()
        assert "on hold" not in text.lower()

    def test_freezing_level_above_summit(self):
        cond = _make_condition()
        outlook = [{"freezing_level_max_m": 3200, "gust_max_kmh": 20}]
        alerts = build_alerts(
            cond, outlook, base_elevation_m=2000, summit_elevation_m=3000
        )
        assert any("above the summit" in a["text"] for a in alerts)

    def test_freezing_level_above_base_only(self):
        cond = _make_condition()
        outlook = [{"freezing_level_max_m": 2500, "gust_max_kmh": 20}]
        alerts = build_alerts(
            cond, outlook, base_elevation_m=2000, summit_elevation_m=3000
        )
        assert any("above the base" in a["text"] for a in alerts)
        assert not any("above the summit" in a["text"] for a in alerts)

    def test_no_alerts_on_calm_day(self):
        cond = _make_condition(wind_gust_kmh=15.0, max_temp_celsius=-3.0)
        outlook = [{"freezing_level_max_m": 1200, "gust_max_kmh": 18}]
        alerts = build_alerts(
            cond, outlook, base_elevation_m=2000, summit_elevation_m=3000
        )
        assert alerts == []
