from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI
from alexapy.const import SKILLS_STORE_ACCEPT


class FakeResponse:
    def __init__(self, *, json_body):
        self._json_body = json_body
        self.status = 200
        self.url = "https://skills-store.amazon.com/app/secure/your-skills-page"

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, email="user@example.com"):
    return SimpleNamespace(email=email)


def mock_requests(monkeypatch, *responses):
    req = AsyncMock(side_effect=list(responses))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)
    return req


@pytest.mark.parametrize(("response", "expected"), [(object(), True), (None, False)])
@pytest.mark.asyncio
async def test_rename_device(monkeypatch, response, expected):
    login = make_login()
    req = mock_requests(monkeypatch, response)

    assert (
        await AlexaAPI.rename_device(login, "G0/1", "A1RABVCI4QCIKC", "ACC1", "Kitchen")
        is expected
    )
    req.assert_awaited_once_with(
        "put",
        login,
        "/api/devices-v2/device/G0%2F1",
        data={
            "accountName": "Kitchen",
            "serialNumber": "G0/1",
            "deviceAccountId": "ACC1",
            "deviceType": "A1RABVCI4QCIKC",
        },
    )


@pytest.mark.parametrize(("serial", "name"), [("", "Kitchen"), ("G01", "")])
@pytest.mark.asyncio
async def test_rename_device_needs_serial_and_name(monkeypatch, serial, name):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.rename_device(make_login(), serial, "T", "ACC1", name)
    req.assert_not_awaited()


def skills_page(products):
    return [
        {"block": "metadata"},
        {"block": "layout", "contents": {"component": "a2s:root"}},
        {"block": "data"},
        {
            "block": "data",
            "contents": [
                {"id": "tokenData", "contents": {"csrfToken": "secret"}},
                {
                    "id": "skillsPageData",
                    "contents": {"mode": "flat", "products": products},
                },
            ],
        },
    ]


@pytest.mark.asyncio
async def test_get_skills(monkeypatch):
    login = make_login()
    products = [
        {
            "title": "Weather",
            "asin": "B01NAM76RE",
            "productMetadata": {"skillId": "amzn1.ask.skill.1"},
            "productDetails": {"skillTypes": ["CONTENT"]},
        }
    ]
    req = mock_requests(monkeypatch, FakeResponse(json_body=skills_page(products)))

    assert await AlexaAPI.get_skills(login) == products
    req.assert_awaited_once_with(
        "get",
        login,
        "/app/secure/your-skills-page",
        additional_headers={"Accept": SKILLS_STORE_ACCEPT},
        query={"deviceType": "app"},
        sub_domain="skills-store",
    )


@pytest.mark.parametrize(
    "body",
    [
        {"not": "a list"},
        [],
        ["text", {"block": "data", "contents": ["text", {"id": "other"}]}],
        [{"block": "layout", "contents": [{"id": "skillsPageData"}]}],
        [{"block": "data", "contents": [{"id": "skillsPageData", "contents": []}]}],
        [
            {
                "block": "data",
                "contents": [{"id": "skillsPageData", "contents": {"products": {}}}],
            }
        ],
    ],
)
@pytest.mark.asyncio
async def test_get_skills_without_skill_list(monkeypatch, body):
    mock_requests(monkeypatch, FakeResponse(json_body=body))

    assert await AlexaAPI.get_skills(make_login()) is None


@pytest.mark.asyncio
async def test_get_skills_no_response(monkeypatch):
    mock_requests(monkeypatch, None)

    assert await AlexaAPI.get_skills(make_login()) is None
