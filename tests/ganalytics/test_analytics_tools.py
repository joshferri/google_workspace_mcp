from unittest.mock import Mock

import pytest

from core.utils import UserInputError
from ganalytics.analytics_tools import (
    _build_report_body,
    _normalize_property,
    get_analytics_metadata,
    list_analytics_properties,
    run_analytics_report,
)


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _body(**overrides):
    args = dict(
        metrics=["sessions"],
        dimensions=None,
        start_date="28daysAgo",
        end_date="today",
        limit=100,
        order_by=None,
        descending=True,
        filter_dimension=None,
        filter_value=None,
        filter_match="EXACT",
    )
    args.update(overrides)
    return _build_report_body(**args)


class TestNormalizeProperty:
    def test_accepts_numeric_id(self):
        assert _normalize_property("123456789") == "properties/123456789"

    def test_accepts_resource_name(self):
        assert _normalize_property("properties/42") == "properties/42"

    def test_rejects_non_numeric(self):
        with pytest.raises(UserInputError):
            _normalize_property("G-ABC123")


class TestBuildReportBody:
    def test_basic_body(self):
        body = _body(dimensions=["sessionSource"])
        assert body["metrics"] == [{"name": "sessions"}]
        assert body["dimensions"] == [{"name": "sessionSource"}]
        assert body["dateRanges"] == [{"startDate": "28daysAgo", "endDate": "today"}]
        assert "orderBys" not in body
        assert "dimensionFilter" not in body

    def test_requires_metric(self):
        with pytest.raises(UserInputError):
            _body(metrics=[])

    def test_rejects_bad_limit(self):
        with pytest.raises(UserInputError):
            _body(limit=0)

    def test_order_by_metric(self):
        body = _body(order_by="sessions", descending=False)
        assert body["orderBys"] == [
            {"metric": {"metricName": "sessions"}, "desc": False}
        ]

    def test_order_by_dimension(self):
        body = _body(dimensions=["date"], order_by="date")
        assert body["orderBys"] == [
            {"dimension": {"dimensionName": "date"}, "desc": True}
        ]

    def test_order_by_unknown_field(self):
        with pytest.raises(UserInputError):
            _body(order_by="pageViews")

    def test_filter(self):
        body = _body(
            filter_dimension="sessionSource",
            filter_value="google",
            filter_match="contains",
        )
        string_filter = body["dimensionFilter"]["filter"]["stringFilter"]
        assert body["dimensionFilter"]["filter"]["fieldName"] == "sessionSource"
        assert string_filter["matchType"] == "CONTAINS"
        assert string_filter["value"] == "google"

    def test_filter_requires_both_parts(self):
        with pytest.raises(UserInputError):
            _body(filter_dimension="sessionSource")

    def test_filter_rejects_unknown_match(self):
        with pytest.raises(UserInputError):
            _body(filter_dimension="a", filter_value="b", filter_match="REGEX")


@pytest.mark.asyncio
async def test_list_properties_paginates_and_formats():
    service = Mock()
    summaries = service.accountSummaries.return_value
    summaries.list.return_value.execute.side_effect = [
        {
            "accountSummaries": [
                {
                    "account": "accounts/1",
                    "displayName": "Lakeside",
                    "propertySummaries": [
                        {"property": "properties/111", "displayName": "Website"}
                    ],
                }
            ],
            "nextPageToken": "p2",
        },
        {"accountSummaries": [{"account": "accounts/2", "displayName": "Empty"}]},
    ]

    result = await _unwrap(list_analytics_properties)(
        service=service, user_google_email="user@example.com"
    )

    assert "Lakeside (ID: 1)" in result
    assert "Website (Property ID: 111)" in result
    assert "(no GA4 properties)" in result
    assert summaries.list.call_args_list[1].kwargs["pageToken"] == "p2"


@pytest.mark.asyncio
async def test_run_report_formats_rows_and_totals():
    service = Mock()
    service.properties.return_value.runReport.return_value.execute.return_value = {
        "dimensionHeaders": [{"name": "sessionSource"}],
        "metricHeaders": [{"name": "sessions"}],
        "rows": [
            {
                "dimensionValues": [{"value": "google"}],
                "metricValues": [{"value": "120"}],
            }
        ],
        "rowCount": 1,
        "totals": [{"metricValues": [{"value": "120"}]}],
    }

    result = await _unwrap(run_analytics_report)(
        service=service,
        user_google_email="user@example.com",
        property_id="111",
        metrics=["sessions"],
        dimensions=["sessionSource"],
    )

    call = service.properties.return_value.runReport.call_args
    assert call.kwargs["property"] == "properties/111"
    assert "sessionSource\tsessions" in result
    assert "google\t120" in result
    assert "TOTAL: sessions=120" in result


@pytest.mark.asyncio
async def test_run_report_no_rows():
    service = Mock()
    service.properties.return_value.runReport.return_value.execute.return_value = {}

    result = await _unwrap(run_analytics_report)(
        service=service,
        user_google_email="user@example.com",
        property_id="111",
        metrics=["sessions"],
    )

    assert result == "No data for properties/111 in that date range."


@pytest.mark.asyncio
async def test_metadata_search_filters_names():
    service = Mock()
    service.properties.return_value.getMetadata.return_value.execute.return_value = {
        "dimensions": [
            {"apiName": "sessionCampaignName", "uiName": "Session campaign"},
            {"apiName": "city", "uiName": "City"},
        ],
        "metrics": [{"apiName": "sessions", "uiName": "Sessions"}],
    }

    result = await _unwrap(get_analytics_metadata)(
        service=service,
        user_google_email="user@example.com",
        property_id="111",
        search="campaign",
    )

    call = service.properties.return_value.getMetadata.call_args
    assert call.kwargs["name"] == "properties/111/metadata"
    assert "sessionCampaignName - Session campaign" in result
    assert "city" not in result
    assert "Metrics (0):" in result
