"""Tests for the widened daily snapshot archive fields (2026-11-29)."""

from decimal import Decimal
from unittest.mock import Mock

import pytest

from services.daily_history_service import DailyHistoryService


@pytest.fixture
def mock_table():
    table = Mock()
    table.put_item.return_value = {}
    table.query.return_value = {"Items": []}
    return table


@pytest.fixture
def service(mock_table):
    return DailyHistoryService(mock_table)


def _record(service, **overrides):
    kwargs = {
        "resort_id": "test-resort",
        "date": "2026-02-20",
        "snowfall_24h_cm": 10.0,
        "snow_depth_cm": 150.0,
        "temp_min_c": -8.0,
        "temp_max_c": -2.0,
        "quality_score": 4.2,
        "snow_quality": "great",
    }
    kwargs.update(overrides)
    return service.record_daily_snapshot(**kwargs)


class TestWidenedSnapshot:
    def test_widened_fields_stored(self, service, mock_table):
        ok = _record(
            service,
            fresh_snow_cm=9.5,
            surface_class="packed_powder",
            ots_base_depth_cm=140.0,
            ots_summit_depth_cm=210.0,
            lifts_open=12,
            lifts_total=14,
            runs_open=80,
            runs_total=95,
        )
        assert ok is True
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert item["fresh_snow_cm"] == Decimal("9.5")
        assert item["surface_class"] == "packed_powder"
        assert item["ots_base_depth_cm"] == Decimal("140.0")
        assert item["ots_summit_depth_cm"] == Decimal("210.0")
        assert item["lifts_open"] == 12
        assert item["runs_total"] == 95
        # Original fields untouched.
        assert item["snowfall_24h_cm"] == Decimal("10.0")
        assert item["snow_quality"] == "great"

    def test_widened_fields_omitted_when_none(self, service, mock_table):
        ok = _record(service)
        assert ok is True
        item = mock_table.put_item.call_args.kwargs["Item"]
        for key in (
            "fresh_snow_cm",
            "surface_class",
            "ots_base_depth_cm",
            "ots_summit_depth_cm",
            "lifts_open",
            "lifts_total",
            "runs_open",
            "runs_total",
        ):
            assert key not in item
