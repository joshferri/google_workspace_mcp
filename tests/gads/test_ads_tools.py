import json
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError

from core.utils import UserInputError
from gads.ads_tools import (
    _date_clause,
    _flatten,
    _normalize_customer_id,
    get_ads_campaign_performance,
    list_ads_accounts,
    run_ads_query,
)


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _response(status, payload):
    resp = Mock()
    resp.status = status
    resp.reason = "OK" if status < 400 else "Error"
    return resp, json.dumps(payload).encode()


def _service(*responses):
    """Mock service whose authorized HTTP session returns *responses* in order."""
    service = Mock()
    service._http.request.side_effect = list(responses)
    return service


@pytest.fixture(autouse=True)
def _ads_env(monkeypatch):
    monkeypatch.delenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", raising=False)
    monkeypatch.delenv("GOOGLE_ADS_API_VERSION", raising=False)


class TestHelpers:
    def test_customer_id_formats(self):
        assert _normalize_customer_id("123-456-7890") == "1234567890"
        assert _normalize_customer_id("customers/1234567890") == "1234567890"

    def test_customer_id_rejects_short(self):
        with pytest.raises(UserInputError):
            _normalize_customer_id("12345")

    def test_date_literal(self):
        assert (
            _date_clause("last_7_days", None, None)
            == "segments.date DURING LAST_7_DAYS"
        )

    def test_date_literal_rejects_unknown(self):
        with pytest.raises(UserInputError):
            _date_clause("LAST_90_DAYS", None, None)

    def test_explicit_dates(self):
        assert (
            _date_clause("LAST_30_DAYS", "2026-10-01", "2026-10-31")
            == "segments.date BETWEEN '2026-10-01' AND '2026-10-31'"
        )

    def test_explicit_dates_validated(self):
        with pytest.raises(UserInputError):
            _date_clause("LAST_30_DAYS", "2026-10-01", None)
        with pytest.raises(UserInputError):
            _date_clause("LAST_30_DAYS", "Oct 1", "2026-10-31")

    def test_flatten(self):
        row = {"campaign": {"name": "Decks"}, "metrics": {"clicks": "5"}}
        assert _flatten(row) == {"campaign.name": "Decks", "metrics.clicks": "5"}


@pytest.mark.asyncio
async def test_query_sends_headers_and_paginates(monkeypatch):
    monkeypatch.setenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "111-222-3333")
    service = _service(
        _response(
            200, {"results": [{"campaign": {"name": "A"}}], "nextPageToken": "n"}
        ),
        _response(200, {"results": [{"campaign": {"name": "B"}}]}),
    )

    result = await _unwrap(run_ads_query)(
        service=service,
        user_google_email="user@example.com",
        customer_id="123-456-7890",
        query="SELECT campaign.name FROM campaign",
    )

    first, second = service._http.request.call_args_list
    assert first.args[0] == (
        "https://googleads.googleapis.com/v26/customers/1234567890/googleAds:search"
    )
    assert first.kwargs["method"] == "POST"
    assert "developer-token" not in first.kwargs["headers"]
    assert first.kwargs["headers"]["login-customer-id"] == "1112223333"
    assert json.loads(second.kwargs["body"])["pageToken"] == "n"
    assert '{"campaign.name": "A"}' in result
    assert '{"campaign.name": "B"}' in result


@pytest.mark.asyncio
async def test_query_respects_max_rows():
    service = _service(
        _response(
            200, {"results": [{"a": 1}, {"a": 2}, {"a": 3}], "nextPageToken": "n"}
        ),
    )

    result = await _unwrap(run_ads_query)(
        service=service,
        user_google_email="user@example.com",
        customer_id="1234567890",
        query="SELECT a FROM b",
        max_rows=2,
    )

    assert service._http.request.call_count == 1
    assert result.startswith("2 rows")


@pytest.mark.asyncio
async def test_query_rejects_non_select():
    with pytest.raises(UserInputError):
        await _unwrap(run_ads_query)(
            service=_service(),
            user_google_email="user@example.com",
            customer_id="1234567890",
            query="mutate something",
        )


@pytest.mark.asyncio
async def test_api_version_override(monkeypatch):
    monkeypatch.setenv("GOOGLE_ADS_API_VERSION", "v27")
    service = _service(_response(200, {"results": [{"a": 1}]}))

    await _unwrap(run_ads_query)(
        service=service,
        user_google_email="user@example.com",
        customer_id="1234567890",
        query="SELECT a FROM b",
    )

    assert service._http.request.call_args.args[0].startswith(
        "https://googleads.googleapis.com/v27/"
    )


@pytest.mark.asyncio
async def test_api_error_raises_http_error():
    service = _service(_response(403, {"error": {"message": "denied"}}))
    with pytest.raises(HttpError):
        await _unwrap(run_ads_query)(
            service=service,
            user_google_email="user@example.com",
            customer_id="1234567890",
            query="SELECT a FROM b",
        )


@pytest.mark.asyncio
async def test_list_accounts_includes_manager_clients():
    service = _service(
        _response(
            200, {"resourceNames": ["customers/1112223333", "customers/4445556666"]}
        ),
        _response(
            200,
            {
                "results": [
                    {
                        "customer": {
                            "descriptiveName": "Lakeside MCC",
                            "currencyCode": "USD",
                            "manager": True,
                        }
                    }
                ]
            },
        ),
        _response(
            200,
            {
                "results": [
                    {
                        "customerClient": {
                            "id": "7778889999",
                            "descriptiveName": "Lakeside Decking",
                            "status": "ENABLED",
                        }
                    }
                ]
            },
        ),
        _response(403, {"error": {"message": "no access"}}),
    )

    result = await _unwrap(list_ads_accounts)(
        service=service, user_google_email="user@example.com"
    )

    calls = service._http.request.call_args_list
    assert "login-customer-id" not in calls[0].kwargs["headers"]
    assert calls[1].kwargs["headers"]["login-customer-id"] == "1112223333"
    assert "Lakeside MCC (ID: 1112223333, USD) [manager]" in result
    assert "Lakeside Decking (ID: 7778889999, ENABLED)" in result
    assert "4445556666: not readable (403)" in result


@pytest.mark.asyncio
async def test_campaign_performance_formats_costs():
    service = _service(
        _response(
            200,
            {
                "results": [
                    {
                        "campaign": {
                            "name": "Deck Builders",
                            "status": "ENABLED",
                            "advertisingChannelType": "SEARCH",
                        },
                        "metrics": {
                            "impressions": "1000",
                            "clicks": "50",
                            "ctr": 0.05,
                            "averageCpc": "2500000",
                            "costMicros": "125000000",
                            "conversions": 5.0,
                            "conversionsValue": 0,
                        },
                    }
                ]
            },
        )
    )

    result = await _unwrap(get_ads_campaign_performance)(
        service=service,
        user_google_email="user@example.com",
        customer_id="1234567890",
        date_range="LAST_7_DAYS",
    )

    query = json.loads(service._http.request.call_args.kwargs["body"])["query"]
    assert "segments.date DURING LAST_7_DAYS" in query
    assert "campaign.status = 'ENABLED'" in query
    assert (
        "Deck Builders\tENABLED\tSEARCH\t1000\t50\t5.00%\t2.50\t125.00\t5.00" in result
    )
    assert (
        "TOTAL: cost=125.00, clicks=50, conversions=5.00, cost_per_conversion=25.00"
        in result
    )
