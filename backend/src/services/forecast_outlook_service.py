"""Forecast outlook service: Slopes-style daily forecast structure.

Two products, both from Open-Meteo (a source we already use):

1. fetch_outlook(): per-day forecast for one resort point with the snowfall
   split into "overnight" (16:00 previous day to 08:00) and "daytime"
   (08:00 to 16:00), so the app can show "Tonight + Daytime = Total" and
   multi-day outlook bars with wind / temperature / freezing-level context.
   Freezing level comes from the same call (freezing_level_height).

2. fetch_week_strips(): batched 7-day daily snowfall + gust + temperature
   summaries for many resorts in a handful of requests (same pattern as
   weekend_ranking_service.fetch_daily_snowfall_forecast), for list rows.

All functions fail soft: any error returns [] / {} rather than raising.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger(__name__)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


def _hour_key(ts: str) -> tuple[str, int] | None:
    """Parse an Open-Meteo local timestamp YYYY-MM-DDTHH:MM."""
    try:
        return ts[:10], int(ts[11:13])
    except (ValueError, IndexError):
        return None


def aggregate_outlook(hourly: dict[str, Any], days: int = 7) -> list[dict[str, Any]]:
    """Aggregate hourly forecast arrays into per-day outlook entries.

    Pure function (unit-testable without HTTP). Expects the Open-Meteo hourly
    block with time, snowfall, temperature_2m, wind_gusts_10m,
    freezing_level_height and weather_code arrays in resort-local time.
    The first date in the series anchors "today"; its overnight window uses
    the previous afternoon hours when present in the payload.
    """
    times = hourly.get("time", [])
    snowfall = hourly.get("snowfall", [])
    temps = hourly.get("temperature_2m", [])
    gusts = hourly.get("wind_gusts_10m", [])
    freeze = hourly.get("freezing_level_height", [])
    codes = hourly.get("weather_code", [])

    if not times:
        return []

    dates: list[str] = []
    for t in times:
        d = t[:10]
        if not dates or dates[-1] != d:
            dates.append(d)
    if not dates:
        return []

    def at(arr: list, i: int) -> float | None:
        if i < len(arr) and arr[i] is not None:
            try:
                return float(arr[i])
            except (TypeError, ValueError):
                return None
        return None

    # Index hours by (date, hour).
    by_hour: dict[tuple[str, int], int] = {}
    for i, t in enumerate(times):
        key = _hour_key(t)
        if key is not None:
            by_hour[key] = i

    def snow_between(start: tuple[str, int], end: tuple[str, int]) -> float:
        total = 0.0
        d = date.fromisoformat(start[0])
        end_d = date.fromisoformat(end[0])
        while d <= end_d:
            for h in range(24):
                if (d.isoformat(), h) < start or (d.isoformat(), h) >= end:
                    continue
                idx = by_hour.get((d.isoformat(), h))
                if idx is not None:
                    v = at(snowfall, idx)
                    if v:
                        total += v
            d += timedelta(days=1)
        return round(total, 1)

    out: list[dict[str, Any]] = []
    for dstr in dates[:days]:
        d = date.fromisoformat(dstr)
        prev = (d - timedelta(days=1)).isoformat()
        overnight = snow_between((prev, 16), (dstr, 8))
        daytime = snow_between((dstr, 8), (dstr, 16))

        day_temps: list[float] = []
        day_gusts: list[float] = []
        day_freeze: list[float] = []
        for h in range(24):
            idx = by_hour.get((dstr, h))
            if idx is None:
                continue
            tv = at(temps, idx)
            if tv is not None:
                day_temps.append(tv)
            gv = at(gusts, idx)
            if gv is not None:
                day_gusts.append(gv)
            fv = at(freeze, idx)
            if fv is not None:
                day_freeze.append(fv)

        code = None
        noon_idx = by_hour.get((dstr, 12))
        if noon_idx is not None and noon_idx < len(codes):
            code = codes[noon_idx]

        out.append(
            {
                "date": dstr,
                "overnight_cm": overnight,
                "daytime_cm": daytime,
                "total_cm": round(overnight + daytime, 1),
                "temp_min_c": round(min(day_temps), 1) if day_temps else None,
                "temp_max_c": round(max(day_temps), 1) if day_temps else None,
                "gust_max_kmh": round(max(day_gusts)) if day_gusts else None,
                "freezing_level_max_m": (
                    round(max(day_freeze)) if day_freeze else None
                ),
                "weather_code": code,
            }
        )
    return out


def fetch_outlook(
    latitude: float,
    longitude: float,
    elevation_m: int,
    timezone_name: str,
    days: int = 7,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Fetch and aggregate the per-day outlook for one resort point."""
    from services.openmeteo_service import _request_with_retry

    params = {
        "latitude": f"{latitude:.4f}",
        "longitude": f"{longitude:.4f}",
        "elevation": str(elevation_m),
        "hourly": (
            "temperature_2m,snowfall,wind_gusts_10m,"
            "freezing_level_height,weather_code"
        ),
        "forecast_days": days + 1,
        "past_days": 1,
        "timezone": timezone_name or "auto",
    }
    try:
        response = _request_with_retry(
            "GET", FORECAST_URL, params=params, timeout=timeout, max_total_seconds=20
        )
        payload = response.json()
    except Exception as e:
        logger.warning("Outlook fetch failed: %s", e)
        return []
    hourly = (payload or {}).get("hourly", {})
    days_out = aggregate_outlook(hourly, days=days + 1)
    # The past_days=1 entry is yesterday (its overnight window reaches back
    # before the payload); drop it so the list starts today.
    return days_out[1:] if len(days_out) > 1 else days_out


def fetch_week_strips(
    resorts: list[Any], days: int = 7, timeout: float = 10.0
) -> dict[str, dict[str, Any]]:
    """Batched 7-day strips for many resorts (list-row week views).

    Returns {resort_id: {"days": [{date, snowfall_cm, gust_max_kmh,
    temp_max_c, temp_min_c}, ...]}}. Resorts without coordinates or with a
    failed chunk are omitted.
    """
    from services.openmeteo_service import _request_with_retry
    from services.weekend_ranking_service import _forecast_point

    located = [(r, p) for r in resorts if (p := _forecast_point(r)) is not None]
    located = [
        (r, p) for r, p in located if p.latitude is not None and p.longitude is not None
    ]
    result: dict[str, dict[str, Any]] = {}
    for i in range(0, len(located), 50):
        chunk = located[i : i + 50]
        params = {
            "latitude": ",".join(f"{p.latitude:.4f}" for _, p in chunk),
            "longitude": ",".join(f"{p.longitude:.4f}" for _, p in chunk),
            "elevation": ",".join(str(p.elevation_meters) for _, p in chunk),
            "daily": (
                "snowfall_sum,wind_gusts_10m_max,"
                "temperature_2m_max,temperature_2m_min,weather_code"
            ),
            "forecast_days": days,
            "timezone": "auto",
        }
        try:
            response = _request_with_retry(
                "GET",
                FORECAST_URL,
                params=params,
                timeout=timeout,
                max_total_seconds=20,
            )
            payload = response.json()
        except Exception as e:
            logger.warning("Week strip fetch failed for chunk %d: %s", i, e)
            continue
        if isinstance(payload, dict):
            payload = [payload]
        for (resort, _), location in zip(chunk, payload, strict=False):
            daily = (location or {}).get("daily", {})
            times = daily.get("time", [])
            series = []
            for j, t in enumerate(times):

                def pick(key: str) -> float | None:
                    arr = daily.get(key, [])
                    if j < len(arr) and arr[j] is not None:
                        return round(float(arr[j]), 1)
                    return None

                code = pick("weather_code")
                series.append(
                    {
                        "date": t,
                        "snowfall_cm": pick("snowfall_sum") or 0.0,
                        "gust_max_kmh": pick("wind_gusts_10m_max"),
                        "temp_max_c": pick("temperature_2m_max"),
                        "temp_min_c": pick("temperature_2m_min"),
                        "weather_code": int(code) if code is not None else None,
                    }
                )
            if series:
                result[resort.resort_id] = {"days": series}
    return result
