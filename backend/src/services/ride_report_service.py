"""Ride report service: a Slopes-style "How it Rides" verdict for Powder Chaser.

Derives a surface classification and a short narrative verdict purely from the
data Powder Chaser already collects per elevation (freeze-thaw analytics,
non-refrozen fresh snow, temps, wind). No community votes, no new sources.

Surface scale (best to hardest), with a 0..1 position for UI sliders:
    powder -> packed_powder -> packed -> granular -> icy -> wet

Copy rules (standing): wind and freezing-level notes are phrased as weather
("gusts may affect upper lifts"), never as lift-status claims. No avalanche
content. A zero snow depth is only described as "no cover" when the merged
quality assessment itself is HORRIBLE (the merger already applies the
two-source rule before a zero reaches a WeatherCondition).
"""

from __future__ import annotations

from typing import Any

from models.weather import SnowQuality, WeatherCondition

SURFACES: dict[str, dict[str, Any]] = {
    "powder": {"label": "Powder", "position": 0.04},
    "packed_powder": {"label": "Packed Powder", "position": 0.22},
    "packed": {"label": "Packed", "position": 0.42},
    "granular": {"label": "Granular", "position": 0.62},
    "icy": {"label": "Icy", "position": 0.82},
    "wet": {"label": "Wet", "position": 0.96},
    "unknown": {"label": "Unknown", "position": 0.5},
}


def _quality(condition: WeatherCondition) -> SnowQuality:
    q = condition.snow_quality
    if isinstance(q, SnowQuality):
        return q
    try:
        return SnowQuality(str(q))
    except ValueError:
        return SnowQuality.UNKNOWN


def classify_surface(condition: WeatherCondition) -> dict[str, Any]:
    """Classify the riding surface from freeze-thaw + fresh snow + temps."""
    quality = _quality(condition)
    fresh = condition.snowfall_after_freeze_cm or 0.0
    fresh_24h = condition.snowfall_24h_cm or 0.0
    max_temp = condition.max_temp_celsius
    ft_ago = condition.last_freeze_thaw_hours_ago
    warming = bool(condition.currently_warming)

    if quality in (SnowQuality.UNKNOWN, SnowQuality.OUT_OF_SEASON):
        key = "unknown"
    elif warming and max_temp >= 4.0:
        # Actively melting: slush regardless of what sits underneath, unless a
        # major fresh fall is covering it right now.
        key = "wet" if fresh < 8.0 else "packed_powder"
    elif quality == SnowQuality.HORRIBLE:
        key = "wet" if max_temp >= 3.0 else "icy"
    elif fresh >= 8.0 and max_temp <= 1.0:
        key = "powder"
    elif fresh >= 3.0 and max_temp <= 2.0:
        key = "packed_powder"
    elif ft_ago is not None and ft_ago <= 36 and fresh < 2.0 and fresh_24h < 2.0:
        # Recent thaw-freeze with nothing fresh to cover the refrozen surface.
        key = "icy"
    elif ft_ago is not None and ft_ago <= 96 and fresh < 3.0:
        # Refrozen surface that has had time to break down into hard grains.
        key = "granular"
    elif quality in (SnowQuality.BAD,):
        key = "icy"
    elif quality in (SnowQuality.POOR, SnowQuality.MEDIOCRE):
        key = "granular"
    elif quality in (SnowQuality.CHAMPAGNE_POWDER, SnowQuality.POWDER_DAY):
        key = "powder"
    elif quality in (SnowQuality.EXCELLENT, SnowQuality.GREAT):
        key = "packed_powder"
    else:
        key = "packed"

    info = SURFACES[key]
    return {"key": key, "label": info["label"], "position": info["position"]}


def _fmt_cm(value: float) -> str:
    if value >= 10:
        return f"{value:.0f} cm"
    return f"{value:.1f} cm".replace(".0", "")


def build_verdict(condition: WeatherCondition, surface_key: str) -> str:
    """Two-to-three sentence narrative verdict, Slopes-style, from our data."""
    quality = _quality(condition)
    fresh = condition.snowfall_after_freeze_cm or 0.0
    snow_24h = condition.snowfall_24h_cm or 0.0
    depth = condition.snow_depth_cm
    max_temp = condition.max_temp_celsius
    min_temp = condition.min_temp_celsius
    ft_ago = condition.last_freeze_thaw_hours_ago
    since_snow = condition.hours_since_last_snowfall
    warming = bool(condition.currently_warming)
    predicted = condition.predicted_snow_24h_cm or 0.0
    gust = condition.wind_gust_kmh or condition.max_wind_gust_24h or 0.0

    parts: list[str] = []

    # Opener: the surface and its main driver.
    if surface_key == "powder":
        parts.append(
            f"Powder day: {_fmt_cm(max(fresh, snow_24h))} of fresh, "
            "non-refrozen snow and cold temperatures keeping it light."
        )
    elif surface_key == "packed_powder":
        parts.append(
            f"Soft packed powder: {_fmt_cm(max(fresh, snow_24h))} of fresh snow "
            "sitting on the base, not yet refrozen."
        )
    elif surface_key == "packed":
        parts.append(
            "Firm, packed snow: no recent thaw-freeze damage and enough cover "
            "for groomed runs to ride well."
        )
    elif surface_key == "granular":
        parts.append(
            "Hard granular surface: the snowpack has been through a thaw-freeze "
            "and broken down into firm grains, with little fresh snow on top."
        )
    elif surface_key == "icy":
        parts.append(
            "Icy: a recent thaw-freeze refroze the surface and almost no new "
            "snow has fallen to cover it."
        )
    elif surface_key == "wet":
        parts.append(
            "Slush: above-freezing temperatures are melting the surface, so "
            "expect soft, wet snow that gets heavier through the day."
        )
    elif quality == SnowQuality.OUT_OF_SEASON:
        parts.append("Out of season: the resort is outside its ski season window.")
    else:
        parts.append("Conditions are unclear from the latest reports.")

    # Middle: freeze-thaw / drought context.
    if surface_key in ("powder", "packed_powder"):
        if ft_ago is not None and ft_ago >= 72:
            parts.append(
                f"No thaw-freeze for {int(ft_ago // 24)} days, so the fresh snow "
                "has stayed soft instead of crusting over."
            )
        elif since_snow is not None and since_snow <= 12:
            parts.append("The snow is still falling or fell within the last few hours.")
    elif surface_key in ("granular", "icy"):
        if since_snow is not None and since_snow >= 72:
            parts.append(
                f"No new snow for {int(since_snow // 24)} days, so the surface "
                "keeps ageing without a refresh."
            )
        if min_temp <= -5:
            parts.append(
                "Overnight cold has locked the surface up hard; it should "
                "soften slightly if the sun gets on it."
            )
    elif surface_key == "wet":
        if depth is not None and depth > 0:
            parts.append(
                f"The base is still {_fmt_cm(depth)} deep, but warmth is eating "
                "into it from the top down."
            )
    elif surface_key == "packed":
        if since_snow is not None and since_snow >= 48:
            parts.append(
                f"The last snowfall was {int(since_snow // 24)} days ago, so the "
                "surface is settled and firm rather than fresh."
            )

    # Close: what is coming.
    if predicted >= 5.0:
        parts.append(
            f"{_fmt_cm(predicted)} of new snow is forecast in the next 24 hours, "
            "which should refresh the surface."
        )
    elif warming and surface_key != "wet":
        parts.append(
            "Temperatures are at ice-forming levels now, so expect the surface "
            "to soften and then refreeze as it cools."
        )
    elif gust >= 70:
        parts.append(
            f"Gusts to {gust:.0f} km/h are in the forecast, which will pack "
            "and scour exposed slopes."
        )
    elif max_temp <= -8:
        parts.append("Deep cold keeps the snow dry and squeaky all day.")

    return " ".join(parts)


def build_alerts(
    condition: WeatherCondition,
    outlook_days: list[dict[str, Any]] | None,
    *,
    base_elevation_m: int | None = None,
    summit_elevation_m: int | None = None,
) -> list[dict[str, str]]:
    """Weather-note banners. Phrased as forecast, never as lift-status claims."""
    alerts: list[dict[str, str]] = []

    gust_candidates = [condition.wind_gust_kmh or 0.0, condition.max_wind_gust_24h or 0.0]
    if outlook_days:
        gust_candidates += [d.get("gust_max_kmh") or 0.0 for d in outlook_days[:2]]
    gust_max = max(gust_candidates) if gust_candidates else 0.0
    if gust_max >= 70:
        alerts.append(
            {
                "kind": "wind",
                "text": (
                    f"Gusts to {gust_max:.0f} km/h in the forecast; "
                    "upper lifts may be affected."
                ),
            }
        )

    if outlook_days:
        freeze_max = max(
            (d.get("freezing_level_max_m") or 0.0) for d in outlook_days[:2]
        )
        if summit_elevation_m and freeze_max >= summit_elevation_m:
            alerts.append(
                {
                    "kind": "freezing_level",
                    "text": (
                        "Freezing level rises above the summit in the forecast; "
                        "rain is likely to the top."
                    ),
                }
            )
        elif base_elevation_m and freeze_max >= base_elevation_m:
            alerts.append(
                {
                    "kind": "freezing_level",
                    "text": (
                        "Freezing level rises above the base in the forecast; "
                        "rain is likely on the lower mountain."
                    ),
                }
            )

    if condition.currently_warming and (condition.max_temp_celsius or 0) >= 5.0:
        alerts.append(
            {
                "kind": "melt",
                "text": (
                    "Above-freezing temperatures are melting the surface; "
                    "expect slush and a refreeze when it cools."
                ),
            }
        )

    return alerts


def build_ride_report(condition: WeatherCondition) -> dict[str, Any]:
    """Surface + verdict + the factors that drove them, for one elevation."""
    surface = classify_surface(condition)
    verdict = build_verdict(condition, surface["key"])
    factors = {
        "fresh_non_refrozen_cm": condition.snowfall_after_freeze_cm,
        "snowfall_24h_cm": condition.snowfall_24h_cm,
        "hours_since_last_snowfall": condition.hours_since_last_snowfall,
        "hours_since_freeze_thaw": condition.last_freeze_thaw_hours_ago,
        "currently_warming": condition.currently_warming,
        "max_temp_celsius": condition.max_temp_celsius,
        "wind_gust_kmh": condition.wind_gust_kmh,
        "snow_depth_cm": condition.snow_depth_cm,
        "snow_quality": _quality(condition).value,
        "snow_score": None,
    }
    return {
        "surface": surface,
        "verdict": verdict,
        "factors": factors,
        "elevation_level": condition.elevation_level,
        "timestamp": condition.timestamp,
    }
