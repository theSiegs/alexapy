"""Regression tests for Amazon WAF interceptor registration and proxy reuse."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from authcaptureproxy.examples.amazon_waf import AmazonWAFInterceptor
from authcaptureproxy.interceptor import InterceptContext
from yarl import URL

from alexapy.alexaproxy import AlexaProxy


def make_login(email="first@example.com", otp="123456"):
    """Build the login interface used by the proxy without network access."""
    return SimpleNamespace(
        start_url="https://www.amazon.com/ap/signin",
        email=email,
        password="password",
        get_totp_token=Mock(return_value=otp),
        session=SimpleNamespace(cookie_jar=Mock()),
        _debug=False,
    )


@pytest.mark.asyncio
async def test_registers_one_amazon_waf_interceptor():
    """Enable the optional Amazon WAF hooks for each new proxy."""
    proxy = AlexaProxy(make_login(), "http://localhost:8123/auth/proxy")
    try:
        assert len(proxy.interceptors) == 1
        assert isinstance(proxy.interceptors[0], AmazonWAFInterceptor)
    finally:
        await proxy.session.aclose()


@pytest.mark.asyncio
async def test_interceptor_survives_success_reset_and_login_changes():
    """Reuse one interceptor and read OTP from the current login after reset."""
    login = make_login()
    proxy = AlexaProxy(login, "http://localhost:8123/auth/proxy")
    interceptor = proxy.interceptors[0] if proxy.interceptors else None
    try:
        for index in range(2):
            proxy.init_query = {"callback_url": "http://localhost:8123/done"}
            response = httpx.Response(
                200,
                request=httpx.Request(
                    "GET",
                    "https://www.amazon.com/ap/maplanding"
                    "?openid.oa2.authorization_code=test-code",
                ),
            )
            assert await proxy.test_amazon_url(response, {}, {}) == URL(
                "http://localhost:8123/done"
            )
            assert login.authorization_code == "test-code"
            login.session.cookie_jar.update_cookies.assert_called_once()
            assert proxy.init_query == {}

            login = make_login(email=f"next{index}@example.com", otp="654321")
            proxy.change_login(login)
            assert proxy.interceptors == [interceptor]
            assert isinstance(interceptor, AmazonWAFInterceptor)
            html = proxy.autofill({"email": login.email}, '<input name="email">')
            assert login.email in html

            context = InterceptContext(
                request=Mock(),
                proxy=proxy,
                access_url=URL("http://localhost:8123/auth/proxy"),
                host_url=URL(login.start_url),
                method="post",
                site="https://www.amazon.com/ap/cvf/verify",
                data={"cvf_aamation_response_token": "invalid"},
            )
            await interceptor.on_request_data(context)
            assert context.data["cvf_aamation_response_token"] == ""
            assert context.data["otpCode"] == "654321"
            assert context.data["rememberDevice"] == "true"
    finally:
        await proxy.session.aclose()
