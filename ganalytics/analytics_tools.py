"""
Google Analytics MCP Tools

This module provides read-only MCP tools for Google Analytics 4 (GA4) using the
Analytics Admin API (to find properties) and the Analytics Data API (to run reports).
"""

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

from mcp.types import ToolAnnotations

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors

logger = logging.getLogger(__name__)

REPORT_LIMIT_DEFAULT = 100
REPORT_LIMIT_MAX = 10_000
METADATA_RESULTS_MAX = 200
FILTER_MATCH_TYPES = {"EXACT", "CONTAINS", "BEGINS_WITH", "ENDS_WITH"}

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def _normalize_property(property_id: str) -> str:
    """Accept '123456789' or 'properties/123456789' and return the resource name."""
    value = (property_id or "").strip()
    if value.startswith("properties/"):
        value = value[len("properties/") :]
    if not re.fullmatch(r"\d+", value):
        raise UserInputError(
            f"Invalid GA4 property ID '{property_id}'. Use the numeric ID from "
            "list_analytics_properties, e.g. '123456789'."
        )
    return f"properties/{value}"


def _build_report_body(
    metrics: List[str],
    dimensions: Optional[List[str]],
    start_date: str,
    end_date: str,
    limit: int,
    order_by: Optional[str],
    descending: bool,
    filter_dimension: Optional[str],
    filter_value: Optional[str],
    filter_match: str,
) -> Dict[str, Any]:
    if not metrics:
        raise UserInputError("At least one metric is required, e.g. ['sessions'].")
    if limit < 1 or limit > REPORT_LIMIT_MAX:
        raise UserInputError(f"limit must be between 1 and {REPORT_LIMIT_MAX}.")

    dimensions = dimensions or []
    body: Dict[str, Any] = {
        "dateRanges": [{"startDate": start_date, "endDate": end_date}],
        "metrics": [{"name": m} for m in metrics],
        "dimensions": [{"name": d} for d in dimensions],
        "limit": limit,
        "metricAggregations": ["TOTAL"],
    }

    if order_by:
        if order_by in metrics:
            body["orderBys"] = [
                {"metric": {"metricName": order_by}, "desc": descending}
            ]
        elif order_by in dimensions:
            body["orderBys"] = [
                {"dimension": {"dimensionName": order_by}, "desc": descending}
            ]
        else:
            raise UserInputError(
                f"order_by '{order_by}' must be one of the requested metrics or dimensions."
            )

    if filter_dimension or filter_value:
        if not (filter_dimension and filter_value):
            raise UserInputError(
                "filter_dimension and filter_value must be provided together."
            )
        match_type = filter_match.upper()
        if match_type not in FILTER_MATCH_TYPES:
            raise UserInputError(
                f"filter_match must be one of {sorted(FILTER_MATCH_TYPES)}."
            )
        body["dimensionFilter"] = {
            "filter": {
                "fieldName": filter_dimension,
                "stringFilter": {
                    "matchType": match_type,
                    "value": filter_value,
                    "caseSensitive": False,
                },
            }
        }

    return body


def _format_report(result: Dict[str, Any], property_name: str) -> str:
    dim_headers = [h["name"] for h in result.get("dimensionHeaders", [])]
    metric_headers = [h["name"] for h in result.get("metricHeaders", [])]
    rows = result.get("rows", [])
    row_count = result.get("rowCount", len(rows))

    if not rows:
        return f"No data for {property_name} in that date range."

    lines = [
        f"GA4 report for {property_name}: showing {len(rows)} of {row_count} rows",
        "\t".join(dim_headers + metric_headers),
    ]
    for row in rows:
        dims = [v.get("value", "") for v in row.get("dimensionValues", [])]
        mets = [v.get("value", "") for v in row.get("metricValues", [])]
        lines.append("\t".join(dims + mets))

    totals = result.get("totals", [])
    if totals:
        total_values = [v.get("value", "") for v in totals[0].get("metricValues", [])]
        lines.append(
            "TOTAL: "
            + ", ".join(f"{m}={v}" for m, v in zip(metric_headers, total_values))
        )

    sampling = result.get("metadata", {}).get("samplingMetadatas")
    if sampling:
        lines.append("\nNote: this report is based on sampled data.")
    return "\n".join(lines)


@server.tool(title="List Analytics Properties", annotations=READ_ONLY_ANNOTATIONS)
@require_google_service("analyticsadmin", "analytics_read")  # type: ignore
@handle_http_errors(
    "list_analytics_properties", is_read_only=True, service_type="analyticsadmin"
)  # type: ignore
async def list_analytics_properties(service: Any, user_google_email: str) -> str:
    """
    List the Google Analytics accounts and GA4 properties the user can access.

    Use the numeric property ID from this list with run_analytics_report.

    Args:
        user_google_email (str): The user's Google email address. Required.

    Returns:
        str: Accounts with their GA4 property names and IDs.
    """
    logger.info(f"[list_analytics_properties] Invoked. Email: '{user_google_email}'")

    summaries: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    while True:
        params: Dict[str, Any] = {"pageSize": 200}
        if page_token:
            params["pageToken"] = page_token
        result = await asyncio.to_thread(
            service.accountSummaries().list(**params).execute
        )
        summaries.extend(result.get("accountSummaries", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break

    if not summaries:
        return f"No Google Analytics accounts found for {user_google_email}."

    lines = [f"Google Analytics properties for {user_google_email}:"]
    for summary in summaries:
        account_id = summary.get("account", "").split("/")[-1]
        lines.append(f"- Account: {summary.get('displayName')} (ID: {account_id})")
        properties = summary.get("propertySummaries", [])
        if not properties:
            lines.append("    (no GA4 properties)")
        for prop in properties:
            prop_id = prop.get("property", "").split("/")[-1]
            lines.append(f"    - {prop.get('displayName')} (Property ID: {prop_id})")
    return "\n".join(lines)


@server.tool(title="Run Analytics Report", annotations=READ_ONLY_ANNOTATIONS)
@require_google_service("analyticsdata", "analytics_read")  # type: ignore
@handle_http_errors(
    "run_analytics_report", is_read_only=True, service_type="analyticsdata"
)  # type: ignore
async def run_analytics_report(
    service: Any,
    user_google_email: str,
    property_id: str,
    metrics: List[str],
    dimensions: Optional[List[str]] = None,
    start_date: str = "28daysAgo",
    end_date: str = "today",
    limit: int = REPORT_LIMIT_DEFAULT,
    order_by: Optional[str] = None,
    descending: bool = True,
    filter_dimension: Optional[str] = None,
    filter_value: Optional[str] = None,
    filter_match: str = "EXACT",
) -> str:
    """
    Run a read-only GA4 report (Analytics Data API runReport).

    Common metrics: sessions, totalUsers, newUsers, screenPageViews, engagementRate,
    conversions, keyEvents, totalRevenue, averageSessionDuration.
    Common dimensions: date, sessionSource, sessionMedium, sessionDefaultChannelGroup,
    sessionCampaignName, landingPage, pagePath, deviceCategory, city, eventName.
    Use get_analytics_metadata to look up any other metric or dimension name.

    Args:
        user_google_email (str): The user's Google email address. Required.
        property_id (str): Numeric GA4 property ID (from list_analytics_properties).
        metrics (List[str]): Metric API names to report, e.g. ["sessions", "conversions"].
        dimensions (Optional[List[str]]): Dimension API names to group by, e.g. ["sessionSource"].
        start_date (str): YYYY-MM-DD, or relative like "28daysAgo", "yesterday", "today". Default "28daysAgo".
        end_date (str): YYYY-MM-DD or relative date. Default "today".
        limit (int): Maximum rows to return (1-10000, default 100).
        order_by (Optional[str]): A requested metric or dimension to sort by.
        descending (bool): Sort descending when order_by is set. Default True.
        filter_dimension (Optional[str]): Dimension to filter on, e.g. "sessionSource".
        filter_value (Optional[str]): Value to match for filter_dimension (case-insensitive).
        filter_match (str): EXACT, CONTAINS, BEGINS_WITH or ENDS_WITH. Default EXACT.

    Returns:
        str: Tab-separated report rows with a TOTAL row.
    """
    property_name = _normalize_property(property_id)
    logger.info(
        f"[run_analytics_report] Invoked. Email: '{user_google_email}', "
        f"property: {property_name}, metrics: {metrics}, dimensions: {dimensions}"
    )
    body = _build_report_body(
        metrics,
        dimensions,
        start_date,
        end_date,
        limit,
        order_by,
        descending,
        filter_dimension,
        filter_value,
        filter_match,
    )
    result = await asyncio.to_thread(
        service.properties().runReport(property=property_name, body=body).execute
    )
    return _format_report(result, property_name)


@server.tool(title="Get Analytics Metadata", annotations=READ_ONLY_ANNOTATIONS)
@require_google_service("analyticsdata", "analytics_read")  # type: ignore
@handle_http_errors(
    "get_analytics_metadata", is_read_only=True, service_type="analyticsdata"
)  # type: ignore
async def get_analytics_metadata(
    service: Any,
    user_google_email: str,
    property_id: str,
    search: Optional[str] = None,
) -> str:
    """
    List the dimension and metric names available for a GA4 property, including custom ones.

    Args:
        user_google_email (str): The user's Google email address. Required.
        property_id (str): Numeric GA4 property ID (from list_analytics_properties).
        search (Optional[str]): Case-insensitive text to filter names, e.g. "campaign".

    Returns:
        str: Matching dimensions and metrics as "apiName - UI name".
    """
    property_name = _normalize_property(property_id)
    logger.info(
        f"[get_analytics_metadata] Invoked. Email: '{user_google_email}', "
        f"property: {property_name}, search: {search!r}"
    )
    result = await asyncio.to_thread(
        service.properties().getMetadata(name=f"{property_name}/metadata").execute
    )

    needle = (search or "").lower()

    def matches(item: Dict[str, Any]) -> bool:
        return (
            not needle
            or needle in item.get("apiName", "").lower()
            or needle in item.get("uiName", "").lower()
        )

    lines: List[str] = []
    for label, key in (("Dimensions", "dimensions"), ("Metrics", "metrics")):
        items = [i for i in result.get(key, []) if matches(i)]
        lines.append(f"{label} ({len(items)}):")
        for item in items[:METADATA_RESULTS_MAX]:
            lines.append(f"- {item.get('apiName')} - {item.get('uiName')}")
        if len(items) > METADATA_RESULTS_MAX:
            lines.append(
                f"  ... {len(items) - METADATA_RESULTS_MAX} more; narrow with search."
            )
    return "\n".join(lines)
