"""Retry of a failed config fetch in ``HttpxTransport.fetch_config`` (CAP-9).

``fetch_config`` makes up to 3 attempts of ``_get_config_json`` and waits
through the module seam ``_sleep`` 0.1 s then 0.3 s between attempts. It
retries only a ``ConfigLoadError`` whose ``status_code`` is ``None`` or 500 to
599. Each retried attempt emits one WARNING record with a redacted endpoint.
``fetch_config_by_experience`` is not retried.

All HTTP is mocked at the route level with RESPX. ``_sleep`` is monkeypatched
to record the waits, so no test sleeps on the wall clock.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

import httpx
import pytest
import respx

import convert_sdk.adapters.transport.httpx_transport as httpx_transport_module
from convert_sdk import RefreshConfig, SDKConfig, TransportConfig
from convert_sdk.adapters.transport.httpx_transport import HttpxTransport
from convert_sdk.config_loader.refresh import ConfigRefresher
from convert_sdk.errors import ConfigLoadError

BASE_URL = "https://cdn-4.convertexperiments.com"
SDK_KEY = "100123/200456-retrykey"
ROUTE_REGEX = r"https://cdn-4\.convertexperiments\.com/api/v1/config/.*"
DEBUG_TOKEN = "dbg-token-s3cr3t-value"
CONFIG_BODY: Dict[str, Any] = {
    "account_id": "100123",
    "project": {"id": "200456"},
    "experiences": [],
    "features": [],
    "goals": [],
    "audiences": [],
    "segments": [],
}


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    """Record every wait requested through the module ``_sleep`` seam."""
    recorded: List[float] = []
    # raising=False keeps a missing seam a failed assertion on the waits, not
    # a fixture error that hides the behaviour under test.
    monkeypatch.setattr(
        httpx_transport_module, "_sleep", recorded.append, raising=False
    )
    return recorded


@pytest.fixture
def transport():
    instance = HttpxTransport(TransportConfig(base_url=BASE_URL))
    yield instance
    instance.close()


def _sdk_records(caplog: pytest.LogCaptureFixture) -> List[logging.LogRecord]:
    return [r for r in caplog.records if r.name.startswith("convert_sdk")]


def _levels(records: List[logging.LogRecord], level: int) -> List[logging.LogRecord]:
    return [r for r in records if r.levelno == level]


@respx.mock
def test_connect_error_503_then_config_returns_after_three_calls(
    transport: HttpxTransport,
    waits: List[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(
        side_effect=[
            httpx.ConnectError("connection refused"),
            httpx.Response(503),
            httpx.Response(200, json=CONFIG_BODY),
        ]
    )

    with caplog.at_level(logging.DEBUG, logger="convert_sdk"):
        body = transport.fetch_config(SDKConfig(sdk_key=SDK_KEY))

    assert body == CONFIG_BODY
    assert route.call_count == 3
    assert waits == [0.1, 0.3]
    records = _sdk_records(caplog)
    warnings = _levels(records, logging.WARNING)
    assert len(warnings) == 2
    assert _levels(records, logging.ERROR) == []
    for record in warnings:
        message = record.getMessage()
        assert SDK_KEY not in message
        assert "?" not in message


@respx.mock
def test_503_on_every_call_raises_after_three_calls(
    transport: HttpxTransport, waits: List[float]
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(return_value=httpx.Response(503))

    with pytest.raises(ConfigLoadError) as excinfo:
        transport.fetch_config(SDKConfig(sdk_key=SDK_KEY))

    assert excinfo.value.status_code == 503
    assert route.call_count == 3
    assert waits == [0.1, 0.3]


@respx.mock
def test_404_is_final_after_one_call(
    transport: HttpxTransport, waits: List[float]
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(return_value=httpx.Response(404))

    with pytest.raises(ConfigLoadError) as excinfo:
        transport.fetch_config(SDKConfig(sdk_key=SDK_KEY))

    assert excinfo.value.status_code == 404
    assert route.call_count == 1
    assert waits == []


@respx.mock
def test_200_invalid_json_is_final_after_one_call(
    transport: HttpxTransport, waits: List[float]
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(
        return_value=httpx.Response(200, content=b"<html>not json</html>")
    )

    with pytest.raises(ConfigLoadError) as excinfo:
        transport.fetch_config(SDKConfig(sdk_key=SDK_KEY))

    assert excinfo.value.status_code == 200
    assert route.call_count == 1
    assert waits == []


@respx.mock
def test_by_experience_503_makes_a_single_call(
    transport: HttpxTransport, waits: List[float]
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(return_value=httpx.Response(503))

    with pytest.raises(ConfigLoadError) as excinfo:
        transport.fetch_config_by_experience(
            SDKConfig(sdk_key="100123/200456-byexp-retry"), "exp-retry-1"
        )

    assert excinfo.value.status_code == 503
    assert route.call_count == 1
    assert waits == []


@respx.mock
def test_refresher_counts_one_failure_after_three_failed_attempts(
    transport: HttpxTransport,
    waits: List[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(return_value=httpx.Response(503))
    config = SDKConfig(
        sdk_key=SDK_KEY,
        transport=TransportConfig(base_url=BASE_URL),
        refresh=RefreshConfig(interval_seconds=300),
    )
    refresher = ConfigRefresher(
        config=config,
        transport=transport,
        on_snapshot=lambda _snapshot: None,
    )

    with caplog.at_level(logging.DEBUG, logger="convert_sdk"):
        refresher._do_refresh()

    assert route.call_count == 3
    assert waits == [0.1, 0.3]
    assert refresher._consecutive_failures == 1


@respx.mock
def test_debug_token_is_not_logged_across_retries(
    waits: List[float], caplog: pytest.LogCaptureFixture
) -> None:
    route = respx.get(url__regex=ROUTE_REGEX).mock(
        side_effect=[
            httpx.ConnectError("connection refused"),
            httpx.Response(502),
            httpx.Response(200, json=CONFIG_BODY),
        ]
    )
    config = SDKConfig(sdk_key=SDK_KEY, debug_token=DEBUG_TOKEN)

    with (
        HttpxTransport(TransportConfig(base_url=BASE_URL)) as transport,
        caplog.at_level(logging.DEBUG, logger="convert_sdk"),
    ):
        body = transport.fetch_config(config)

    assert body == CONFIG_BODY
    assert route.call_count == 3
    # The token really travelled on the request, so its absence from the logs
    # is not vacuous.
    assert all(
        call.request.url.params.get("debug_token") == DEBUG_TOKEN
        for call in route.calls
    )
    records = _sdk_records(caplog)
    assert len(_levels(records, logging.WARNING)) == 2
    for record in records:
        assert DEBUG_TOKEN not in record.getMessage()
        assert DEBUG_TOKEN not in str(record.msg)
        assert DEBUG_TOKEN not in str(record.args)
    assert DEBUG_TOKEN not in caplog.text
