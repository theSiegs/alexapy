"""Tests for chunk reassembly in HTTP2EchoClient.on_message.

The failure these tests cover: the directives stream is delivered as
arbitrary chunks, not whole multipart parts. A directive longer than one
chunk (PUSH_AUDIO_PLAYER_STATE grew past that once Amazon Music began
attaching a "quality" block) arrived as two fragments that each failed to
parse as JSON and were silently discarded, so playback state never reached
the consumer while small pushes such as PUSH_VOLUME_CHANGE still did.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from alexapy.alexahttp2 import HTTP2EchoClient

BOUNDARY = "--------abcde123"


def _make_client() -> HTTP2EchoClient:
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
    )


def _part(directive: dict, newline: str = "\n") -> str:
    return (
        f"{BOUNDARY}{newline}Content-Type: application/json{newline}{newline}"
        f"{json.dumps(directive)}{newline}"
    )


def _directive(command: str, size: int = 0) -> dict:
    return {
        "directive": {
            "header": {"name": "RenderUpdate"},
            "payload": {
                "renderingUpdates": [
                    {"resourceId": command, "resourceMetadata": "x" * size}
                ]
            },
        }
    }


async def _feed(client: HTTP2EchoClient, stream: str, chunk_size: int) -> list:
    for start in range(0, len(stream), chunk_size):
        await client.on_message(stream[start : start + chunk_size])
    await asyncio.sleep(0)  # let scheduled msg_callback tasks run
    return [call.args[0] for call in client.msg_callback.await_args_list]


@pytest.mark.asyncio
async def test_directive_split_across_chunks_is_delivered_once():
    """A directive longer than one chunk is reassembled, not dropped."""
    client = _make_client()
    big = _directive("PUSH_AUDIO_PLAYER_STATE", size=1500)
    stream = _part(big) + BOUNDARY + "\n"

    received = await _feed(client, stream, chunk_size=1024)

    assert received == [big]
    assert client._pending_line == ""


@pytest.mark.asyncio
async def test_small_directives_still_parse_alongside_large_ones():
    """Reassembly does not disturb parts that already fit in one chunk."""
    client = _make_client()
    big = _directive("PUSH_AUDIO_PLAYER_STATE", size=1500)
    small = _directive("PUSH_VOLUME_CHANGE")
    stream = _part(small) + _part(big) + _part(small) + BOUNDARY + "\n"

    received = await _feed(client, stream, chunk_size=1024)

    assert received == [small, big, small]


@pytest.mark.asyncio
async def test_boundary_split_across_chunks_is_still_recognized():
    """A chunk edge inside the boundary line must not create a bogus boundary."""
    client = _make_client()
    small = _directive("PUSH_VOLUME_CHANGE")
    stream = _part(small) + BOUNDARY + "\n"
    # Chunk edge lands four characters into the first boundary line.
    chunks = [stream[:4], stream[4:]]

    for chunk in chunks:
        await client.on_message(chunk)
    await asyncio.sleep(0)

    assert client.boundary == BOUNDARY
    assert [c.args[0] for c in client.msg_callback.await_args_list] == [small]


@pytest.mark.asyncio
async def test_crlf_lines_are_parsed():
    """CRLF line endings are tolerated as splitlines() tolerated them."""
    client = _make_client()
    small = _directive("PUSH_VOLUME_CHANGE")
    stream = _part(small, newline="\r\n") + BOUNDARY + "\r\n"

    received = await _feed(client, stream, chunk_size=7)

    assert received == [small]
    assert client.boundary == BOUNDARY


@pytest.mark.asyncio
async def test_unterminated_reauth_body_is_not_held_back():
    """An auth failure body without a trailing newline still triggers relogin."""
    client = _make_client()
    client.handle_login_error = AsyncMock()

    await client.on_message(
        "Unable to authenticate the request. "
        "Please provide a valid authorization token."
    )

    client.handle_login_error.assert_awaited_once()
    assert client._pending_line == ""
