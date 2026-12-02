"""
Google Ads MCP Tools

This module provides read-only MCP tools for the Google Ads API.

The Google Ads API has no discovery document bundled with google-api-python-client,
so these tools call its REST API directly. The service decorator still handles
authentication: it builds a small bundled client ("googleads" in SERVICE_CONFIGS)
whose authorized HTTP session carries the user's credentials, and the tools reuse
that session. Only search endpoints are called, so the tools cannot change anything
in the Google Ads account.

API access is granted to the Google Cloud project that owns the OAuth client (Google
Ads API Overview page in Cloud Console). Developer tokens were sunset on 2026-09-09:
the API ignores the developer-token header and will reject it in a future version,
so none is sent.

Configuration (environment variables):
    GOOGLE_ADS_LOGIN_CUSTOMER_ID: Optional. Manager account ID to access client accounts through.
    GOOGLE_ADS_API_VERSION: Optional. Defaults to ADS_API_VERSION_DEFAULT.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from googleapiclient.errors import HttpError  # type: ignore
from mcp.types import ToolAnnotations

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors

logger = logging.getLogger(__name__)

ADS_API_BASE_URL = "https://googleads.googleapis.com"
# v26 is supported until November 2027 (developers.google.com/google-ads/api/docs/sunset-dates).
ADS_API_VERSION_DEFAULT = "v26"
QUERY_MAX_ROWS_DEFAULT = 500
QUERY_MAX_ROWS_MAX = 10_000
LIST_ACCOUNTS_MAX = 50
DATE_RANGE_LITERALS = {
    "TODAY",
    "YESTERDAY",
    "LAST_7_DAYS",
    "LAST_14_DAYS",
    "LAST_30_DAYS",
    "LAST_BUSINESS_WEEK",
    "THIS_MONTH",
    "LAST_MONTH",
    "THIS_WEEK_SUN_TODAY",
    "THIS_WEEK_MON_TODAY",
    "LAST_WEEK_SUN_SAT",
    "LAST_WEEK_MON_SUN",
}

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def _normalize_customer_id(customer_id: str) -> str:
    """Accept '123-456-7890', '1234567890' or 'customers/1234567890'."""
    value = (customer_id or "").strip()
    if value.startswith("customers/"):
        value = value[len("customers/") :]
    value = value.replace("-", "")
    if not re.fullmatch(r"\d{10}", value):
        raise UserInputError(
            f"Invalid Google Ads customer ID '{customer_id}'. Use the 10-digit ID "
            "from list_ads_accounts, e.g. '123-456-7890'."
        )
    return value


def _ads_headers(login_customer_id: Optional[str]) -> Dict[str, str]:
    headers = {"content-type": "application/json"}
    if login_customer_id:
        headers["login-customer-id"] = login_customer_id
    return headers


def _configured_login_customer_id() -> Optional[str]:
    value = os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "").strip()
    return _normalize_customer_id(value) if value else None


def _api_url(path: str) -> str:
    version = os.getenv("GOOGLE_ADS_API_VERSION", "").strip() or ADS_API_VERSION_DEFAULT
    return f"{ADS_API_BASE_URL}/{version}/{path}"


async def _ads_request(
    service: Any,
    method: str,
    path: str,
    login_customer_id: Optional[str],
    body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Call the Google Ads REST API with the user's authorized HTTP session."""
    url = _api_url(path)
    headers = _ads_headers(login_customer_id)
    payload = json.dumps(body) if body is not None else None
    resp, content = await asyncio.to_thread(
        service._http.request, url, method=method, body=payload, headers=headers
    )
    if resp.status >= 400:
        # Raise the standard client error so handle_http_errors formats it like
        # every other Google API failure (auth hints, API-not-enabled links).
        raise HttpError(resp, content, uri=url)
    return json.loads(content or b"{}")


async def _search(
    service: Any,
    customer_id: str,
    query: str,
    login_customer_id: Optional[str],
    max_rows: int,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    while len(rows) < max_rows:
        body: Dict[str, Any] = {"query": query}
        if page_token:
            body["pageToken"] = page_token
        result = await _ads_request(
            service,
            "POST",
            f"customers/{customer_id}/googleAds:search",
            login_customer_id,
            body,
        )
        rows.extend(result.get("results", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return rows[:max_rows]


def _flatten(row: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
    """Flatten nested result objects to dotted keys, e.g. campaign.name."""
    flat: Dict[str, Any] = {}
    for key, value in row.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{name}."))
        else:
            flat[name] = value
    return flat


def _micros_to_units(value: Any) -> str:
    try:
        return f"{int(value) / 1_000_000:,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _date_clause(
    date_range: str, start_date: Optional[str], end_date: Optional[str]
) -> str:
    if start_date or end_date:
        if not (start_date and end_date):
            raise UserInputError("start_date and end_date must be provided together.")
        for value in (start_date, end_date):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise UserInputError(f"Dates must be YYYY-MM-DD, got '{value}'.")
        return f"segments.date BETWEEN '{start_date}' AND '{end_date}'"
    literal = date_range.strip().upper()
    if literal not in DATE_RANGE_LITERALS:
        raise UserInputError(
            f"date_range must be one of {sorted(DATE_RANGE_LITERALS)}, or pass "
            "start_date and end_date."
        )
    return f"segments.date DURING {literal}"


@server.tool(title="List Google Ads Accounts", annotations=READ_ONLY_ANNOTATIONS)
@require_google_service("googleads", "ads")  # type: ignore
@handle_http_errors("list_ads_accounts", is_read_only=True, service_type="googleads")  # type: ignore
async def list_ads_accounts(service: Any, user_google_email: str) -> str:
    """
    List the Google Ads accounts the user can access, including client accounts under a manager.

    Args:
        user_google_email (str): The user's Google email address. Required.

    Returns:
        str: Account IDs and names, marking manager and test accounts.
    """
    logger.info(f"[list_ads_accounts] Invoked. Email: '{user_google_email}'")

    result = await _ads_request(
        service, "GET", "customers:listAccessibleCustomers", None
    )
    customer_ids = [name.split("/")[-1] for name in result.get("resourceNames", [])][
        :LIST_ACCOUNTS_MAX
    ]
    if not customer_ids:
        return f"No Google Ads accounts are accessible to {user_google_email}."

    lines = [f"Google Ads accounts for {user_google_email}:"]
    for customer_id in customer_ids:
        try:
            rows = await _search(
                service,
                customer_id,
                "SELECT customer.id, customer.descriptive_name, customer.currency_code, "
                "customer.manager, customer.test_account FROM customer LIMIT 1",
                customer_id,
                1,
            )
        except HttpError as error:
            lines.append(f"- {customer_id}: not readable ({error.resp.status})")
            continue
        customer = rows[0].get("customer", {}) if rows else {}
        tags = []
        if customer.get("manager"):
            tags.append("manager")
        if customer.get("testAccount"):
            tags.append("test")
        tag_text = f" [{', '.join(tags)}]" if tags else ""
        lines.append(
            f"- {customer.get('descriptiveName') or '(no name)'} "
            f"(ID: {customer_id}, {customer.get('currencyCode', '?')}){tag_text}"
        )

        if customer.get("manager"):
            try:
                clients = await _search(
                    service,
                    customer_id,
                    "SELECT customer_client.id, customer_client.descriptive_name, "
                    "customer_client.manager, customer_client.status FROM customer_client "
                    "WHERE customer_client.level = 1",
                    customer_id,
                    QUERY_MAX_ROWS_MAX,
                )
            except HttpError as error:
                lines.append(f"    (client accounts not readable: {error.resp.status})")
                continue
            for client_row in clients:
                client = client_row.get("customerClient", {})
                lines.append(
                    f"    - {client.get('descriptiveName') or '(no name)'} "
                    f"(ID: {client.get('id')}, {client.get('status', '?')})"
                    f"{' [manager]' if client.get('manager') else ''}"
                )
    return "\n".join(lines)


@server.tool(title="Run Google Ads Query", annotations=READ_ONLY_ANNOTATIONS)
@require_google_service("googleads", "ads")  # type: ignore
@handle_http_errors("run_ads_query", is_read_only=True, service_type="googleads")  # type: ignore
async def run_ads_query(
    service: Any,
    user_google_email: str,
    customer_id: str,
    query: str,
    max_rows: int = QUERY_MAX_ROWS_DEFAULT,
) -> str:
    """
    Run a read-only Google Ads Query Language (GAQL) SELECT query against an account.

    Example: SELECT campaign.name, ad_group.name, metrics.clicks, metrics.cost_micros
    FROM ad_group WHERE segments.date DURING LAST_30_DAYS ORDER BY metrics.cost_micros DESC
    Costs are returned in micros (divide by 1,000,000 for the account currency).
    Useful resources: campaign, ad_group, ad_group_ad, keyword_view, search_term_view,
    geographic_view, campaign_budget, conversion_action.

    Args:
        user_google_email (str): The user's Google email address. Required.
        customer_id (str): 10-digit Google Ads account ID (dashes optional).
        query (str): A GAQL SELECT query.
        max_rows (int): Maximum rows to return (1-10000, default 500).

    Returns:
        str: One JSON object per row with dotted field names.
    """
    customer_id = _normalize_customer_id(customer_id)
    if not re.match(r"^\s*SELECT\b", query, re.IGNORECASE):
        raise UserInputError("Only GAQL SELECT queries are supported.")
    if max_rows < 1 or max_rows > QUERY_MAX_ROWS_MAX:
        raise UserInputError(f"max_rows must be between 1 and {QUERY_MAX_ROWS_MAX}.")
    logger.info(
        f"[run_ads_query] Invoked. Email: '{user_google_email}', customer: {customer_id}"
    )

    rows = await _search(
        service, customer_id, query, _configured_login_customer_id(), max_rows
    )
    if not rows:
        return f"Query returned no rows for account {customer_id}."
    lines = [f"{len(rows)} rows for account {customer_id}:"]
    lines.extend(json.dumps(_flatten(row), ensure_ascii=False) for row in rows)
    return "\n".join(lines)


@server.tool(
    title="Get Google Ads Campaign Performance", annotations=READ_ONLY_ANNOTATIONS
)
@require_google_service("googleads", "ads")  # type: ignore
@handle_http_errors(
    "get_ads_campaign_performance", is_read_only=True, service_type="googleads"
)  # type: ignore
async def get_ads_campaign_performance(
    service: Any,
    user_google_email: str,
    customer_id: str,
    date_range: str = "LAST_30_DAYS",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    include_paused: bool = False,
) -> str:
    """
    Summarize spend and results per campaign for a Google Ads account.

    Args:
        user_google_email (str): The user's Google email address. Required.
        customer_id (str): 10-digit Google Ads account ID (dashes optional).
        date_range (str): GAQL date literal such as LAST_7_DAYS, LAST_30_DAYS, THIS_MONTH,
            LAST_MONTH. Ignored when start_date and end_date are given. Default LAST_30_DAYS.
        start_date (Optional[str]): YYYY-MM-DD start, used with end_date.
        end_date (Optional[str]): YYYY-MM-DD end, used with start_date.
        include_paused (bool): Include paused campaigns. Removed campaigns are always excluded.

    Returns:
        str: Tab-separated rows per campaign (cost in account currency) and a total line.
    """
    customer_id = _normalize_customer_id(customer_id)
    date_clause = _date_clause(date_range, start_date, end_date)
    status_clause = (
        "campaign.status != 'REMOVED'"
        if include_paused
        else "campaign.status = 'ENABLED'"
    )
    query = (
        "SELECT campaign.id, campaign.name, campaign.status, "
        "campaign.advertising_channel_type, metrics.impressions, metrics.clicks, "
        "metrics.ctr, metrics.average_cpc, metrics.cost_micros, metrics.conversions, "
        "metrics.conversions_value FROM campaign "
        f"WHERE {date_clause} AND {status_clause} "
        "ORDER BY metrics.cost_micros DESC"
    )
    logger.info(
        f"[get_ads_campaign_performance] Invoked. Email: '{user_google_email}', "
        f"customer: {customer_id}, {date_clause}"
    )

    rows = await _search(
        service,
        customer_id,
        query,
        _configured_login_customer_id(),
        QUERY_MAX_ROWS_MAX,
    )
    if not rows:
        return f"No campaign activity for account {customer_id} ({date_clause})."

    lines = [
        f"Campaign performance for account {customer_id} ({date_clause}):",
        "campaign\tstatus\ttype\timpressions\tclicks\tctr\tavg_cpc\tcost\tconversions\tconv_value",
    ]
    total_cost = 0
    total_clicks = 0
    total_conversions = 0.0
    for row in rows:
        campaign = row.get("campaign", {})
        metrics = row.get("metrics", {})
        total_cost += int(metrics.get("costMicros", 0) or 0)
        total_clicks += int(metrics.get("clicks", 0) or 0)
        total_conversions += float(metrics.get("conversions", 0) or 0)
        lines.append(
            "\t".join(
                [
                    str(campaign.get("name", "")),
                    str(campaign.get("status", "")),
                    str(campaign.get("advertisingChannelType", "")),
                    str(metrics.get("impressions", 0)),
                    str(metrics.get("clicks", 0)),
                    f"{float(metrics.get('ctr', 0) or 0):.2%}",
                    _micros_to_units(metrics.get("averageCpc", 0)),
                    _micros_to_units(metrics.get("costMicros", 0)),
                    f"{float(metrics.get('conversions', 0) or 0):.2f}",
                    f"{float(metrics.get('conversionsValue', 0) or 0):.2f}",
                ]
            )
        )
    cost_per_conversion = (
        _micros_to_units(total_cost / total_conversions) if total_conversions else "n/a"
    )
    lines.append(
        f"TOTAL: cost={_micros_to_units(total_cost)}, clicks={total_clicks}, "
        f"conversions={total_conversions:.2f}, cost_per_conversion={cost_per_conversion}"
    )
    return "\n".join(lines)
