"""Lambda handler for processing weather data.

Supports two modes:
1. Sequential mode (default): Processes all resorts in a single Lambda
2. Parallel mode: Orchestrates multiple worker Lambdas by region

Set PARALLEL_PROCESSING=true to enable parallel mode.
"""

import gzip
import json
import logging
import os
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.exceptions import ClientError

from models.weather import WeatherCondition
from services.api_budget import (
    WEATHERKIT_DAILY_BUDGET,
    ApiBudget,
    get_demand_resort_ids,
)
from services.daily_history_service import DailyHistoryService
from services.multi_source_merger import MultiSourceMerger, SourceData
from services.onthesnow_scraper import OnTheSnowScraper, terrain_fields
from services.openmeteo_service import OpenMeteoService
from services.resort_service import ResortService
from services.snow_quality_service import SnowQualityService
from services.snow_summary_service import SnowSummaryService
from services.snowforecast_scraper import fresh_cache_entries
from utils.dynamodb_utils import prepare_for_dynamodb
from utils.season_utils import is_in_active_window

# Configure logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Initialize AWS clients
dynamodb = boto3.resource("dynamodb")
lambda_client = boto3.client("lambda")
s3_client = boto3.client("s3")

# Environment variables
RESORTS_TABLE = os.environ.get("RESORTS_TABLE", "snow-tracker-resorts-dev")
WEATHER_CONDITIONS_TABLE = os.environ.get(
    "WEATHER_CONDITIONS_TABLE", "snow-tracker-weather-conditions-dev"
)
SNOW_SUMMARY_TABLE = os.environ.get(
    "SNOW_SUMMARY_TABLE", "snow-tracker-snow-summary-dev"
)
DAILY_HISTORY_TABLE = os.environ.get(
    "DAILY_HISTORY_TABLE", "snow-tracker-daily-history-dev"
)
ENABLE_SCRAPING = os.environ.get("ENABLE_SCRAPING", "true").lower() == "true"
ENABLE_SNOWFORECAST = os.environ.get("ENABLE_SNOWFORECAST", "false").lower() == "true"
ENABLE_WEATHERKIT = os.environ.get("ENABLE_WEATHERKIT", "false").lower() == "true"
WEBSITE_BUCKET = os.environ.get("WEBSITE_BUCKET", "")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
PARALLEL_PROCESSING = os.environ.get("PARALLEL_PROCESSING", "false").lower() == "true"
WEATHER_WORKER_LAMBDA = os.environ.get(
    "WEATHER_WORKER_LAMBDA", f"snow-tracker-weather-worker-{ENVIRONMENT}"
)
# Number of elevation points to process concurrently (for sequential mode)
ELEVATION_CONCURRENCY = int(os.environ.get("ELEVATION_CONCURRENCY", "5"))
# Enable static JSON API generation after weather processing
ENABLE_STATIC_JSON = os.environ.get("ENABLE_STATIC_JSON", "true").lower() == "true"

# TTL for weather conditions: 60 days (extended from 7 days)
WEATHER_CONDITIONS_TTL_DAYS = 60

# Pre-season polling buffer (days). Resorts are polled starting this many
# days before the season start to catch opening-day storms and populate the
# forecast view before opening.
POLLING_PRE_SEASON_DAYS = 21

# Refresh discipline: resorts someone wants (viewed in the last 48h or
# favorited) refresh every hour; every other resort refreshes once every
# COLD_REFRESH_HOURS, spread evenly over the hours by a stable hash.
COLD_REFRESH_HOURS = int(os.environ.get("COLD_REFRESH_HOURS", "6"))
if COLD_REFRESH_HOURS < 1 or 24 % COLD_REFRESH_HOURS:
    # Slots must tile the day evenly or some resorts wait longer than a cycle
    COLD_REFRESH_HOURS = 6
USER_PREFERENCES_TABLE = os.environ.get("USER_PREFERENCES_TABLE", "")

_weatherkit_budget: ApiBudget | None = None


def _get_weatherkit_budget() -> ApiBudget:
    global _weatherkit_budget
    if _weatherkit_budget is None:
        _weatherkit_budget = ApiBudget("weatherkit", WEATHERKIT_DAILY_BUDGET)
    return _weatherkit_budget


def refresh_slot(resort_id: str, cold_refresh_hours: int = COLD_REFRESH_HOURS) -> int:
    """Stable hour slot (0..cold_refresh_hours-1) for a resort's cold refresh."""
    return zlib.crc32(resort_id.encode()) % cold_refresh_hours


def get_favorite_resort_ids() -> set[str]:
    """All resorts favorited by any user (small table: few users)."""
    if not USER_PREFERENCES_TABLE:
        return set()
    table = dynamodb.Table(USER_PREFERENCES_TABLE)
    ids: set[str] = set()
    kwargs: dict[str, Any] = {"ProjectionExpression": "favorite_resorts"}
    try:
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                ids.update(item.get("favorite_resorts") or [])
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    except Exception as e:
        logger.warning(f"Failed to read favorite resorts: {e}")
    return ids


def select_due_resorts(
    resorts: list,
    demand_ids: set[str],
    now: datetime,
    cold_refresh_hours: int = COLD_REFRESH_HOURS,
) -> tuple[list, int]:
    """Resorts to refresh this hour and how many of them are demand-driven."""
    current_slot = now.hour % cold_refresh_hours
    due = []
    hot = 0
    for r in resorts:
        if r.resort_id in demand_ids:
            due.append(r)
            hot += 1
        elif refresh_slot(r.resort_id, cold_refresh_hours) == current_slot:
            due.append(r)
    return due, hot


def get_remaining_time_ms(context) -> int:
    """Get remaining Lambda execution time in milliseconds."""
    if context and hasattr(context, "get_remaining_time_in_millis"):
        return context.get_remaining_time_in_millis()
    return 600000  # Default 10 minutes if no context


def _archive_raw_data_to_s3(
    raw_data_items: list[dict], region: str, environment: str
) -> None:
    """Archive raw weather data to S3 if current hour is an archival hour (6, 14, 22 UTC)."""
    archival_hours = {6, 14, 22}
    current_hour = datetime.now(UTC).hour
    if current_hour not in archival_hours:
        return
    if not raw_data_items:
        return

    now = datetime.now(UTC)
    key = f"raw-data/{now.strftime('%Y/%m/%d/%H')}/{region}.json.gz"

    payload = {
        "archived_at": now.isoformat(),
        "environment": environment,
        "region": region,
        "resort_count": len({item["resort_id"] for item in raw_data_items}),
        "conditions": raw_data_items,
    }

    compressed = gzip.compress(json.dumps(payload, default=str).encode())
    s3_client.put_object(
        Bucket=WEBSITE_BUCKET,
        Key=key,
        Body=compressed,
        ContentType="application/gzip",
        StorageClass="STANDARD_IA",
    )
    logger.info(
        f"Archived {len(raw_data_items)} raw data items to s3://{WEBSITE_BUCKET}/{key} "
        f"({len(compressed)} bytes compressed)"
    )


def _load_snowforecast_cache_processor() -> dict[str, Any]:
    """Load Snow-Forecast cache from S3 for the processor. Returns empty dict on failure."""
    if not ENABLE_SNOWFORECAST or not WEBSITE_BUCKET:
        return {}
    try:
        s3 = boto3.client("s3")
        response = s3.get_object(
            Bucket=WEBSITE_BUCKET, Key="data/snowforecast-cache.json"
        )
        data = json.loads(response["Body"].read().decode("utf-8"))
        fresh = fresh_cache_entries(data)
        total = len(data.get("resorts", {})) if isinstance(data, dict) else 0
        if total and len(fresh) < total:
            logger.info(
                f"Snow-Forecast cache: using {len(fresh)}/{total} fresh entries"
            )
        return fresh
    except Exception as e:
        logger.warning(f"Failed to load Snow-Forecast cache from S3: {e}")
        return {}


def _build_supplementary_sources_processor(
    resort_id: str,
    scraper: OnTheSnowScraper | None,
    scraped_data: Any | None,
    snowforecast_cache: dict[str, Any],
    weatherkit_service: Any | None,
    lat: float,
    lon: float,
    elevation_level: str,
) -> list[SourceData]:
    """Build list of supplementary SourceData from available sources."""
    sources: list[SourceData] = []

    # OnTheSnow scraped data
    if scraped_data and scraper:
        depth = scraper._get_scraped_depth_for_level(scraped_data, elevation_level)
        sources.append(
            SourceData(
                source_name="onthesnow",
                snowfall_24h_cm=getattr(scraped_data, "snowfall_24h_cm", None),
                snowfall_48h_cm=getattr(scraped_data, "snowfall_48h_cm", None),
                snowfall_72h_cm=getattr(scraped_data, "snowfall_72h_cm", None),
                snow_depth_cm=depth,
                raw_data={
                    "snowfall_24h_inches": getattr(
                        scraped_data, "snowfall_24h_inches", None
                    ),
                    "snowfall_48h_inches": getattr(
                        scraped_data, "snowfall_48h_inches", None
                    ),
                    "snowfall_72h_inches": getattr(
                        scraped_data, "snowfall_72h_inches", None
                    ),
                    "base_depth_inches": getattr(
                        scraped_data, "base_depth_inches", None
                    ),
                    "summit_depth_inches": getattr(
                        scraped_data, "summit_depth_inches", None
                    ),
                    "surface_conditions": getattr(
                        scraped_data, "surface_conditions", None
                    ),
                    "source_url": getattr(scraped_data, "source_url", None),
                },
            )
        )

    # Snow-Forecast cached data
    if ENABLE_SNOWFORECAST and resort_id in snowforecast_cache:
        sf_data = snowforecast_cache[resort_id]
        if elevation_level == "base":
            sf_depth = sf_data.get("lower_depth_cm")
        elif elevation_level == "top":
            sf_depth = sf_data.get("upper_depth_cm") or sf_data.get("lower_depth_cm")
        else:  # mid
            upper = sf_data.get("upper_depth_cm")
            lower = sf_data.get("lower_depth_cm")
            if upper is not None and lower is not None:
                sf_depth = (upper + lower) / 2.0
            else:
                sf_depth = upper or lower
        sources.append(
            SourceData(
                source_name="snowforecast",
                snowfall_24h_cm=sf_data.get("snowfall_24h_cm"),
                snowfall_48h_cm=sf_data.get("snowfall_48h_cm"),
                snowfall_72h_cm=sf_data.get("snowfall_72h_cm"),
                snow_depth_cm=sf_depth,
                surface_conditions=sf_data.get("surface_conditions"),
                raw_data=sf_data,
            )
        )

    # WeatherKit inline fetch
    if ENABLE_WEATHERKIT and weatherkit_service:
        try:
            wk_data = weatherkit_service.get_weather(
                lat, lon, resort_id=resort_id, budget=_get_weatherkit_budget()
            )
            if wk_data:
                sources.append(
                    SourceData(
                        source_name="weatherkit",
                        snowfall_24h_cm=wk_data.snowfall_24h_cm,
                        temperature_c=wk_data.temperature_c,
                        raw_data={
                            "snowfall_24h_mm": wk_data.snowfall_24h_mm,
                            "precipitation_type": wk_data.precipitation_type,
                        },
                    )
                )
        except Exception as e:
            logger.warning(f"WeatherKit failed for {resort_id}: {e}")

    return sources


def process_elevation_point(
    elevation_point: Any,
    resort_id: str,
    weather_service: OpenMeteoService,
    snow_quality_service: SnowQualityService,
    weather_conditions_table,
    scraper: OnTheSnowScraper | None,
    scraped_data: Any | None,
    snow_summary_service: SnowSummaryService | None = None,
    daily_history_service: DailyHistoryService | None = None,
    snowforecast_cache: dict[str, Any] | None = None,
    weatherkit_service: Any | None = None,
) -> dict[str, Any]:
    """Process a single elevation point and save the weather condition.

    Also updates the snow summary table with accumulated snowfall data.

    Returns a dict with success status, the weather condition, and any error info.
    """
    result = {"success": False, "error": None, "level": None, "weather_condition": None}

    try:
        level = (
            elevation_point.level.value
            if hasattr(elevation_point.level, "value")
            else elevation_point.level
        )
        result["level"] = level

        # Get existing snow summary for this resort/elevation
        last_known_freeze_date = None
        existing_summary = None
        if snow_summary_service:
            existing_summary = snow_summary_service.get_or_create_summary(
                resort_id, level
            )
            last_known_freeze_date = existing_summary.get("last_freeze_date")

        # Fetch current weather data from Open-Meteo
        # Pass the last known freeze date for better accumulation tracking
        weather_data = weather_service.get_current_weather(
            latitude=elevation_point.latitude,
            longitude=elevation_point.longitude,
            elevation_meters=elevation_point.elevation_meters,
            last_known_freeze_date=last_known_freeze_date,
        )

        # Merge with all available supplementary sources
        supplementary_sources = _build_supplementary_sources_processor(
            resort_id=resort_id,
            scraper=scraper,
            scraped_data=scraped_data,
            snowforecast_cache=snowforecast_cache or {},
            weatherkit_service=weatherkit_service,
            lat=elevation_point.latitude,
            lon=elevation_point.longitude,
            elevation_level=level,
        )
        if supplementary_sources:
            weather_data = MultiSourceMerger.merge(
                weather_data, supplementary_sources, elevation_level=level
            )

        # Ensure cumulative snowfall windows are consistent after all merges
        # (scraper may override 24h but not 48h/72h, creating inconsistency)
        s24 = weather_data.get("snowfall_24h_cm", 0.0)
        s48 = weather_data.get("snowfall_48h_cm", 0.0)
        s72 = weather_data.get("snowfall_72h_cm", 0.0)
        if s48 < s24:
            weather_data["snowfall_48h_cm"] = s24
            s48 = s24
        if s72 < s48:
            weather_data["snowfall_72h_cm"] = s48

        # Update snow summary based on weather data
        if snow_summary_service and existing_summary:
            freeze_detected = weather_data.get("freeze_event_detected", False)
            detected_freeze_date = weather_data.get("detected_freeze_date")

            if freeze_detected and detected_freeze_date:
                # New freeze event detected - record it and reset accumulation
                snow_summary_service.record_freeze_event(
                    resort_id=resort_id,
                    elevation_level=level,
                    freeze_date=detected_freeze_date,
                )
                # After recording freeze, snowfall_after_freeze from Open-Meteo is accurate
                # Update the summary with the new accumulation
                snow_summary_service.update_summary(
                    resort_id=resort_id,
                    elevation_level=level,
                    last_freeze_date=detected_freeze_date,
                    snowfall_since_freeze_cm=weather_data.get(
                        "snowfall_after_freeze_cm", 0.0
                    ),
                    total_season_snowfall_cm=(
                        existing_summary.get("total_season_snowfall_cm", 0.0)
                        + weather_data.get("snowfall_24h_cm", 0.0)
                    ),
                    last_updated=datetime.now(UTC).isoformat(),
                    season_start_date=existing_summary.get("season_start_date"),
                )
            else:
                # No new freeze - accumulate snowfall
                # Use the Open-Meteo snowfall_after_freeze if no freeze in 14 days
                # Otherwise add new snowfall to existing summary
                existing_accumulation = existing_summary.get(
                    "snowfall_since_freeze_cm", 0.0
                )
                openmeteo_accumulation = weather_data.get(
                    "snowfall_after_freeze_cm", 0.0
                )

                # If Open-Meteo can see the full history since freeze, use its value
                # Otherwise, add new snowfall to our tracked accumulation
                last_freeze_hours = weather_data.get("last_freeze_thaw_hours_ago")
                if last_freeze_hours and last_freeze_hours >= 336:  # 14 days
                    # Freeze is older than Open-Meteo can see
                    # Add Open-Meteo's 14-day accumulation to our existing total
                    new_accumulation = existing_accumulation + weather_data.get(
                        "snowfall_24h_cm", 0.0
                    )
                    # Only update if we have new snowfall
                    if weather_data.get("snowfall_24h_cm", 0.0) > 0:
                        snow_summary_service.update_summary(
                            resort_id=resort_id,
                            elevation_level=level,
                            last_freeze_date=existing_summary.get("last_freeze_date"),
                            snowfall_since_freeze_cm=new_accumulation,
                            total_season_snowfall_cm=(
                                existing_summary.get("total_season_snowfall_cm", 0.0)
                                + weather_data.get("snowfall_24h_cm", 0.0)
                            ),
                            last_updated=datetime.now(UTC).isoformat(),
                            season_start_date=existing_summary.get("season_start_date"),
                        )
                else:
                    # Open-Meteo can see the freeze - use its accumulation value
                    snow_summary_service.update_summary(
                        resort_id=resort_id,
                        elevation_level=level,
                        last_freeze_date=existing_summary.get("last_freeze_date"),
                        snowfall_since_freeze_cm=openmeteo_accumulation,
                        total_season_snowfall_cm=(
                            existing_summary.get("total_season_snowfall_cm", 0.0)
                            + max(0, openmeteo_accumulation - existing_accumulation)
                        ),
                        last_updated=datetime.now(UTC).isoformat(),
                        season_start_date=existing_summary.get("season_start_date"),
                    )

                # Use the higher accumulation value for weather condition
                weather_data["snowfall_after_freeze_cm"] = max(
                    openmeteo_accumulation, existing_accumulation
                )

        # Create weather condition object
        weather_condition = WeatherCondition(
            resort_id=resort_id,
            elevation_level=level,
            timestamp=datetime.now(UTC).isoformat(),
            **weather_data,
        )

        # Lift/terrain status feeds the "Best this weekend" ranking
        if scraped_data is not None:
            for key, value in terrain_fields(scraped_data).items():
                setattr(weather_condition, key, value)

        # Assess snow quality (pass elevation for ML model)
        elev_m = getattr(elevation_point, "elevation_meters", None)
        snow_quality, fresh_snow_cm, confidence, quality_score = (
            snow_quality_service.assess_snow_quality(
                weather_condition, elevation_m=elev_m
            )
        )

        # Update condition with assessment results
        weather_condition.snow_quality = snow_quality
        weather_condition.fresh_snow_cm = fresh_snow_cm
        weather_condition.confidence_level = confidence
        weather_condition.quality_score = quality_score

        # Set TTL (expire after 60 days - extended from 7 days)
        weather_condition.ttl = int(
            datetime.now(UTC).timestamp() + WEATHER_CONDITIONS_TTL_DAYS * 24 * 60 * 60
        )

        # Save to DynamoDB
        save_weather_condition(weather_conditions_table, weather_condition)

        # Record daily history snapshot for mid elevation only
        # (one record per resort per day for charting)
        if daily_history_service and level == "mid":
            try:
                snow_quality_str = (
                    weather_condition.snow_quality.value
                    if hasattr(weather_condition.snow_quality, "value")
                    else str(weather_condition.snow_quality)
                )
                daily_history_service.record_daily_snapshot(
                    resort_id=resort_id,
                    date=datetime.now(UTC).strftime("%Y-%m-%d"),
                    snowfall_24h_cm=weather_condition.snowfall_24h_cm,
                    snow_depth_cm=weather_condition.snow_depth_cm,
                    temp_min_c=weather_condition.min_temp_celsius,
                    temp_max_c=weather_condition.max_temp_celsius,
                    quality_score=weather_condition.quality_score,
                    snow_quality=snow_quality_str,
                    wind_speed_kmh=weather_condition.wind_speed_kmh,
                    fresh_snow_cm=getattr(
                        weather_condition, "fresh_snow_cm", None
                    ),
                    surface_class=_surface_class_for(weather_condition),
                    ots_base_depth_cm=(
                        scraped_data.base_depth_cm
                        if scraped_data is not None
                        else None
                    ),
                    ots_summit_depth_cm=(
                        scraped_data.summit_depth_cm
                        if scraped_data is not None
                        else None
                    ),
                    lifts_open=getattr(weather_condition, "lifts_open", None),
                    lifts_total=getattr(weather_condition, "lifts_total", None),
                    runs_open=getattr(weather_condition, "runs_open", None),
                    runs_total=getattr(weather_condition, "runs_total", None),
                )
            except Exception as hist_err:
                logger.warning(
                    f"Failed to record daily history for {resort_id}: {hist_err}"
                )

        result["success"] = True
        result["weather_condition"] = weather_condition
        result["raw_data"] = getattr(weather_condition, "raw_data", None)
        result["resort_id"] = resort_id

    except Exception as e:
        result["error"] = str(e)
        logger.error(
            f"Error processing elevation {result['level']} for {resort_id}: {e}"
        )

    return result




def _surface_class_for(condition) -> str | None:
    """Surface classification for the daily archive (best effort)."""
    try:
        from services.ride_report_service import classify_surface

        return classify_surface(condition)["key"]
    except Exception:
        return None


# Minimum time buffer before timeout (60 seconds)
MIN_TIME_BUFFER_MS = 60000


def orchestrate_parallel_processing(context, force_all: bool = False) -> dict[str, Any]:
    """
    Orchestrate parallel weather processing by invoking worker Lambdas.

    Groups resorts by region and invokes a separate Lambda for each region.
    This allows processing all resorts in parallel, avoiding timeout issues.

    Returns:
        Dict with orchestration results
    """
    start_time = datetime.now(UTC)
    logger.info("Starting parallel weather processing orchestration")

    # Get all resorts
    resort_service = ResortService(dynamodb.Table(RESORTS_TABLE))
    all_resorts = resort_service.get_all_resorts()

    if not all_resorts:
        return {
            "statusCode": 200,
            "body": json.dumps({"message": "No resorts to process"}),
        }

    # Filter to only resorts currently in their (buffered) season window.
    # Out-of-season resorts are skipped entirely — no Open-Meteo call, no
    # scrape, no DynamoDB write.
    now = datetime.now(UTC)
    resorts = [
        r
        for r in all_resorts
        if is_in_active_window(r, now, pre_season_days=POLLING_PRE_SEASON_DAYS)
    ]
    skipped_off_season = len(all_resorts) - len(resorts)
    if skipped_off_season:
        logger.info(
            f"Season filter: skipping {skipped_off_season} out-of-season resorts "
            f"(polling {len(resorts)} of {len(all_resorts)})"
        )

    if not resorts:
        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "message": "All resorts out of season; nothing to process",
                    "total_resorts": len(all_resorts),
                    "skipped_off_season": skipped_off_season,
                }
            ),
        }

    # Only fan out to resorts that are due (demand-driven or TTL rotation)
    in_season_count = len(resorts)
    hot_count = 0
    if not force_all:
        demand_ids = get_demand_resort_ids() | get_favorite_resort_ids()
        resorts, hot_count = select_due_resorts(
            resorts, demand_ids, now, COLD_REFRESH_HOURS
        )
    logger.info(
        f"Refresh filter: {len(resorts)} of {in_season_count} in-season resorts due "
        f"({hot_count} by demand, cold refresh every {COLD_REFRESH_HOURS}h, "
        f"force_all={force_all})"
    )

    # Group resorts by region
    resorts_by_region: dict[str, list[str]] = defaultdict(list)
    for resort in resorts:
        region = getattr(resort, "region", "unknown")
        resorts_by_region[region].append(resort.resort_id)

    logger.info(f"Grouped {len(resorts)} resorts into {len(resorts_by_region)} regions")

    # Split large regions into chunks of max 100 resorts per worker
    MAX_RESORTS_PER_WORKER = 100
    chunked_regions: dict[str, list[str]] = {}
    for region, resort_ids in resorts_by_region.items():
        if len(resort_ids) <= MAX_RESORTS_PER_WORKER:
            chunked_regions[region] = resort_ids
        else:
            for i in range(0, len(resort_ids), MAX_RESORTS_PER_WORKER):
                chunk = resort_ids[i : i + MAX_RESORTS_PER_WORKER]
                chunk_key = f"{region}_chunk{i // MAX_RESORTS_PER_WORKER}"
                chunked_regions[chunk_key] = chunk
            logger.info(
                f"Split region {region} ({len(resort_ids)} resorts) into "
                f"{(len(resort_ids) + MAX_RESORTS_PER_WORKER - 1) // MAX_RESORTS_PER_WORKER} chunks"
            )

    logger.info(f"Total workers to invoke: {len(chunked_regions)}")

    # Invoke worker Lambda for each region/chunk (asynchronously)
    invocations = []
    for region, resort_ids in chunked_regions.items():
        try:
            payload = {
                "resort_ids": resort_ids,
                "region": region,
            }

            logger.info(
                f"Invoking worker for region {region} with {len(resort_ids)} resorts"
            )

            response = lambda_client.invoke(
                FunctionName=WEATHER_WORKER_LAMBDA,
                InvocationType="Event",  # Async invocation
                Payload=json.dumps(payload),
            )

            invocations.append(
                {
                    "region": region,
                    "resort_count": len(resort_ids),
                    "status_code": response.get("StatusCode"),
                    "success": response.get("StatusCode") == 202,
                }
            )

        except Exception as e:
            logger.error(f"Failed to invoke worker for region {region}: {e}")
            invocations.append(
                {
                    "region": region,
                    "resort_count": len(resort_ids),
                    "error": str(e),
                    "success": False,
                }
            )

    # Calculate results
    successful = sum(1 for i in invocations if i.get("success"))
    failed = len(invocations) - successful
    duration = (datetime.now(UTC) - start_time).total_seconds()

    logger.info(
        f"Orchestration complete: {successful}/{len(invocations)} workers invoked, "
        f"{len(resorts)} resorts dispatched in {duration:.2f}s"
    )

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "message": f"Dispatched {len(resorts)} resorts to {successful} workers",
                "mode": "parallel",
                "workers_invoked": successful,
                "workers_failed": failed,
                "total_resorts": len(resorts),
                "skipped_off_season": skipped_off_season,
                "in_season_resorts": in_season_count,
                "demand_resorts": hot_count,
                "regions": list(chunked_regions.keys()),
                "duration_seconds": duration,
                "invocations": invocations,
            }
        ),
    }


def weather_processor_handler(event: dict[str, Any], context) -> dict[str, Any]:
    """
    Lambda handler for scheduled weather data processing.

    This function:
    1. Fetches all active resorts from DynamoDB
    2. Retrieves current weather data for each elevation point
    3. Optionally scrapes resort-reported data from OnTheSnow
    4. Merges data sources for higher accuracy
    5. Processes data through snow quality algorithm
    6. Stores results in weather conditions table

    Handles graceful timeout:
    - Checks remaining time before each resort
    - Stops processing if < 60s remaining
    - Next cron invocation will process remaining resorts

    Args:
        event: Lambda event (scheduled CloudWatch event)
        context: Lambda context object

    Returns:
        Dict with processing results and statistics
    """
    try:
        logger.info(f"Starting weather processing at {datetime.now(UTC).isoformat()}")

        # Check if parallel processing is enabled
        if PARALLEL_PROCESSING:
            logger.info("Parallel processing mode enabled - orchestrating workers")
            return orchestrate_parallel_processing(
                context, force_all=bool((event or {}).get("force_all"))
            )

        logger.info(
            "Sequential processing mode (set PARALLEL_PROCESSING=true for parallel)"
        )

        # Initialize services
        resort_service = ResortService(dynamodb.Table(RESORTS_TABLE))
        weather_service = OpenMeteoService()
        snow_quality_service = SnowQualityService()
        snow_summary_service = SnowSummaryService(dynamodb.Table(SNOW_SUMMARY_TABLE))
        daily_history_service = DailyHistoryService(dynamodb.Table(DAILY_HISTORY_TABLE))

        # Initialize scraper if enabled
        scraper = OnTheSnowScraper() if ENABLE_SCRAPING else None
        if scraper:
            logger.info("OnTheSnow scraping enabled")

        # Load Snow-Forecast cache from S3 (one read per invocation)
        snowforecast_cache = _load_snowforecast_cache_processor()
        if snowforecast_cache:
            logger.info(
                f"Loaded Snow-Forecast cache with {len(snowforecast_cache)} resorts"
            )

        # Initialize WeatherKit service if enabled
        weatherkit_service = None
        if ENABLE_WEATHERKIT:
            try:
                from services.weatherkit_service import WeatherKitService

                weatherkit_service = WeatherKitService()
                if weatherkit_service.configured:
                    logger.info("WeatherKit service initialized")
                else:
                    logger.info("WeatherKit not configured - missing credentials")
                    weatherkit_service = None
            except ImportError:
                logger.warning("WeatherKit service not available (PyJWT not installed)")

        logger.info(
            f"Snow summary service initialized with table: {SNOW_SUMMARY_TABLE}"
        )
        logger.info(
            f"Daily history service initialized with table: {DAILY_HISTORY_TABLE}"
        )

        # Statistics tracking
        stats = {
            "resorts_processed": 0,
            "resorts_skipped": 0,
            "resorts_skipped_off_season": 0,
            "elevation_points_processed": 0,
            "conditions_saved": 0,
            "scraper_hits": 0,
            "scraper_misses": 0,
            "errors": 0,
            "start_time": datetime.now(UTC).isoformat(),
            "timeout_graceful": False,
        }

        # Get all active resorts, then filter to those in their season window.
        # Out-of-season resorts are skipped entirely — no Open-Meteo, no scrape,
        # no DynamoDB write. See utils/season_utils.py for window logic.
        all_resorts = resort_service.get_all_resorts()
        now = datetime.now(UTC)
        resorts = [
            r
            for r in all_resorts
            if is_in_active_window(r, now, pre_season_days=POLLING_PRE_SEASON_DAYS)
        ]
        stats["resorts_skipped_off_season"] = len(all_resorts) - len(resorts)
        if stats["resorts_skipped_off_season"]:
            logger.info(
                f"Season filter: skipping {stats['resorts_skipped_off_season']} "
                f"out-of-season resorts "
                f"(polling {len(resorts)} of {len(all_resorts)})"
            )
        logger.info(f"Found {len(resorts)} resorts to process")

        weather_conditions_table = dynamodb.Table(WEATHER_CONDITIONS_TABLE)

        # Collect raw data for archival
        raw_data_items = []

        for resort in resorts:
            # Check remaining time before processing each resort
            remaining_ms = get_remaining_time_ms(context)
            if remaining_ms < MIN_TIME_BUFFER_MS:
                logger.warning(
                    f"Approaching timeout ({remaining_ms}ms remaining), "
                    f"stopping gracefully after {stats['resorts_processed']} resorts. "
                    f"Skipping {len(resorts) - stats['resorts_processed']} resorts."
                )
                stats["timeout_graceful"] = True
                stats["resorts_skipped"] = len(resorts) - stats["resorts_processed"]
                break
            try:
                logger.info(f"Processing resort: {resort.name} ({resort.resort_id})")

                # Try to get scraped data for this resort (once per resort, not per elevation)
                scraped_data = None
                if scraper and scraper.is_resort_supported(resort.resort_id):
                    try:
                        scraped_data = scraper.get_snow_report(resort.resort_id)
                        if scraped_data:
                            stats["scraper_hits"] += 1
                            logger.info(
                                f"Got scraped data for {resort.resort_id}: "
                                f"24h={scraped_data.snowfall_24h_cm}cm, "
                                f"48h={scraped_data.snowfall_48h_cm}cm"
                            )
                        else:
                            stats["scraper_misses"] += 1
                    except Exception as e:
                        logger.warning(f"Scraper failed for {resort.resort_id}: {e}")
                        stats["scraper_misses"] += 1

                # Process elevation points concurrently using ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=ELEVATION_CONCURRENCY) as executor:
                    futures = {
                        executor.submit(
                            process_elevation_point,
                            elevation_point,
                            resort.resort_id,
                            weather_service,
                            snow_quality_service,
                            weather_conditions_table,
                            scraper,
                            scraped_data,
                            snow_summary_service,
                            daily_history_service,
                            snowforecast_cache,
                            weatherkit_service,
                        ): elevation_point
                        for elevation_point in resort.elevation_points
                    }

                    for future in as_completed(futures):
                        result = future.result()
                        if result["success"]:
                            stats["elevation_points_processed"] += 1
                            stats["conditions_saved"] += 1
                            if result.get("raw_data"):
                                raw_data_items.append(
                                    {
                                        "resort_id": result["resort_id"],
                                        "elevation_level": result["level"],
                                        "raw_data": result["raw_data"],
                                    }
                                )

                            # Log success
                            weather_condition = result["weather_condition"]
                            if weather_condition:
                                quality_str = (
                                    weather_condition.snow_quality.value
                                    if hasattr(weather_condition.snow_quality, "value")
                                    else weather_condition.snow_quality
                                )
                                confidence_str = (
                                    weather_condition.confidence_level.value
                                    if hasattr(
                                        weather_condition.confidence_level, "value"
                                    )
                                    else weather_condition.confidence_level
                                )
                                logger.info(
                                    f"Processed {resort.resort_id} {result['level']}: "
                                    f"Quality={quality_str}, "
                                    f"Fresh Snow={weather_condition.fresh_snow_cm}cm, "
                                    f"Confidence={confidence_str}"
                                )
                        else:
                            stats["errors"] += 1

                stats["resorts_processed"] += 1

            except Exception as e:
                logger.error(f"Error processing resort {resort.resort_id}: {str(e)}")
                stats["errors"] += 1

        # Archive raw weather data to S3 (only at archival hours)
        if WEBSITE_BUCKET:
            try:
                _archive_raw_data_to_s3(raw_data_items, "sequential", ENVIRONMENT)
            except Exception as e:
                logger.error(f"Failed to archive raw data to S3: {e}")

        stats["end_time"] = datetime.now(UTC).isoformat()
        stats["duration_seconds"] = (
            datetime.fromisoformat(stats["end_time"].replace("Z", "+00:00"))
            - datetime.fromisoformat(stats["start_time"].replace("Z", "+00:00"))
        ).total_seconds()

        if stats["timeout_graceful"]:
            logger.info(
                f"Weather processing stopped gracefully due to timeout. "
                f"Processed {stats['resorts_processed']}/{len(resorts)} resorts. "
                f"Remaining {stats['resorts_skipped']} will be processed in next cron run."
            )
        else:
            logger.info(f"Weather processing completed. Stats: {stats}")

            # Generate static JSON API files after successful processing
            if ENABLE_STATIC_JSON:
                try:
                    logger.info("Generating static JSON API files...")
                    from services.static_json_generator import generate_static_json_api

                    json_result = generate_static_json_api()
                    stats["static_json"] = json_result
                    logger.info(
                        f"Static JSON generation complete: {json_result.get('files', [])}"
                    )
                except Exception as json_error:
                    logger.error(f"Failed to generate static JSON: {json_error}")
                    stats["static_json_error"] = str(json_error)

        message = (
            "Weather processing stopped gracefully (timeout)"
            if stats["timeout_graceful"]
            else "Weather processing completed successfully"
        )

        return {
            "statusCode": 200,
            "body": json.dumps({"message": message, "stats": stats}),
        }

    except Exception as e:
        logger.error(f"Fatal error in weather processing: {str(e)}")

        return {
            "statusCode": 500,
            "body": json.dumps(
                {"message": "Weather processing failed", "error": str(e)}
            ),
        }


def save_weather_condition(table, weather_condition: WeatherCondition) -> None:
    """Save weather condition to DynamoDB table."""
    try:
        # Convert Pydantic model to DynamoDB item
        # Note: use_enum_values=True in Config already converts enums to strings
        item = weather_condition.model_dump(exclude={"raw_data"})

        # Convert floats to Decimal for DynamoDB compatibility
        item = prepare_for_dynamodb(item)

        table.put_item(Item=item)

    except ClientError as e:
        logger.error(f"Error saving weather condition to DynamoDB: {str(e)}")
        raise
    except Exception as e:
        logger.error(f"Unexpected error saving weather condition: {str(e)}")
        raise


def scheduled_weather_update_handler(event: dict[str, Any], context) -> dict[str, Any]:
    """
    Handler specifically for CloudWatch scheduled events.

    This is a wrapper around the main weather processor that handles
    CloudWatch Events trigger format.
    """
    logger.info("Triggered by CloudWatch scheduled event")
    logger.info(f"Event: {json.dumps(event, indent=2)}")

    # CloudWatch events have a different structure
    if (
        event.get("source") == "aws.events"
        and event.get("detail-type") == "Scheduled Event"
    ):
        # This is a scheduled trigger
        return weather_processor_handler(event, context)
    else:
        logger.warning(f"Unexpected event type: {event}")
        return {
            "statusCode": 400,
            "body": json.dumps(
                {"message": "Invalid event type for scheduled weather update"}
            ),
        }
