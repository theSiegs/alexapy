"""Tests for Amazon login form actions."""

import pytest

from alexapy.alexalogin import AlexaLogin


@pytest.mark.asyncio
async def test_process_page_resolves_relative_form_action(tmp_path) -> None:
    """Resolve a relative form action against the current page URL."""
    login = AlexaLogin(
        "amazon.co.uk",
        "user@example.com",
        "password",
        lambda filename: str(tmp_path / filename),
    )
    html = """
        <form name="signIn" method="post" action="/ax/claim?arb=test">
          <input name="email" value="">
          <input name="password" value="">
        </form>
    """

    try:
        result = await login._process_page(
            html, "https://www.amazon.co.uk/ap/signin"
        )
    finally:
        await login.close()

    assert result == "https://www.amazon.co.uk/ax/claim?arb=test"
