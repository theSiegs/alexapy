"""Tests for stale-stream detection in HTTP2EchoClient.

The failure these tests cover: Amazon's push endpoint sometimes stops
serving a directives stream without closing it. The transport still looks
open, the separate /ping request still succeeds (httpx opens a fresh
connection for it), but no data ever arrives. Without a read timeout the
stream hangs forever and media state silently freezes.
"""

import asyncio
import datetime
import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from alexapy.alexahttp2 import HTTP2EchoClient


def _make_client(**kwargs) -> HTTP2EchoClient:
    login = MagicMock()
    login.session = object()
    login.url = "amazon.com"
    login.access_token = "test-token"
    return HTTP2EchoClient(
        login,
        msg_callback=AsyncMock(),
        open_callback=AsyncMock(),
        close_callback=AsyncMock(),
        error_callback=AsyncMock(),
        loop=asyncio.get_event_loop(),
        **kwargs,
    )


class _FakeResponse:
    """Streaming response that delivers one keepalive then goes silent."""

    status_code = 200

    async def aiter_text(self):
        yield "--------abcde123\n"
        raise httpx.ReadTimeout("simulated silent stream")


class _FakeStream:
    def __init__(self, response):
        self._response = response
        self.kwargs = None

    def __call__(self, *args, **kwargs):
        self.kwargs = kwargs
        return self

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc_info):
        return False


@pytest.mark.asyncio
async def test_read_timeout_is_passed_to_stream():
    """The stream request bounds the gap between chunks, not the total time."""
    client = _make_client()
    fake = _FakeStream(_FakeResponse())
    client.client = MagicMock()
    client.client.stream = fake
    client.client.aclose = AsyncMock()

    await client.process_messages()

    timeout = fake.kwargs["timeout"]
    assert timeout.read == 300
    assert timeout.connect is None
    assert timeout.pool is None


@pytest.mark.asyncio
async def test_read_timeout_none_disables_check():
    """read_timeout=None restores the previous unbounded behavior."""
    client = _make_client(read_timeout=None)
    fake = _FakeStream(_FakeResponse())
    client.client = MagicMock()
    client.client.stream = fake
    client.client.aclose = AsyncMock()

    await client.process_messages()

    assert fake.kwargs["timeout"].read is None


@pytest.mark.asyncio
async def test_silent_stream_closes_and_notifies():
    """A ReadTimeout after open is handled as a disconnect, not an error.

    The consumer's close_callback must fire so its reconnect logic runs,
    and the exception must not propagate (matching how RemoteProtocolError
    disconnects are handled).
    """
    client = _make_client()
    fake = _FakeStream(_FakeResponse())
    client.client = MagicMock()
    client.client.stream = fake
    client.client.aclose = AsyncMock()

    await client.process_messages()  # must not raise

    assert client._closing is True
    # on_close schedules the callback on the loop; let it run.
    await asyncio.sleep(0)
    client.close_callback.assert_awaited()
    client.open_callback.assert_awaited()


@pytest.mark.asyncio
async def test_read_timeout_before_open_raises(caplog):
    """A stream that times out before ever opening is a failed connect."""
    client = _make_client()

    # Simulate the timeout surfacing before the 200 handshake completes.
    class _FailingStream(_FakeStream):
        async def __aenter__(self):
            raise httpx.ReadTimeout("simulated dead connect")

    client.client = MagicMock()
    client.client.stream = _FailingStream(None)
    client.client.aclose = AsyncMock()

    with (
        caplog.at_level(logging.DEBUG, logger="alexapy.alexahttp2"),
        pytest.raises(httpx.ReadTimeout),
    ):
        await client.process_messages()

    # The dedicated stale-stream branch must handle it, not the generic
    # exception handler (which would log "HTTP2 exception:" instead).
    assert "HTTP2 stream silent for" in caplog.text
    assert "HTTP2 exception" not in caplog.text

    # A failed connect never signals "open", but close is still notified
    # exactly once (via the shared finally), matching the other error paths.
    await asyncio.sleep(0)
    client.open_callback.assert_not_awaited()
    client.close_callback.assert_awaited_once()


@pytest.mark.parametrize("bad_value", [0, -1, -0.5])
def test_non_positive_read_timeout_rejected(bad_value):
    """A read_timeout of zero or less is a programming error, not a valid opt-out.

    Constructed without a loop so the check is exercised outside a running
    event loop; __init__ validates before it touches asyncio.
    """
    login = MagicMock()
    login.session = object()
    login.url = "amazon.com"
    login.access_token = "test-token"
    with pytest.raises(ValueError):
        HTTP2EchoClient(
            login,
            msg_callback=AsyncMock(),
            open_callback=AsyncMock(),
            close_callback=AsyncMock(),
            error_callback=AsyncMock(),
            read_timeout=bad_value,
        )


@pytest.mark.asyncio
async def test_last_activity_tracks_stream_data():
    """last_activity exposes when data last arrived, for consumer watchdogs."""
    client = _make_client()
    assert client.last_activity is None

    before = datetime.datetime.now(datetime.UTC)
    await client.on_message('{"directive": {}}')
    assert client.last_activity is not None
    assert client.last_activity >= before
