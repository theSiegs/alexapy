"""Persons (Alexa voice ID) kept in normalized voice history records."""

import logging
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy import hide_person
from alexapy.alexaapi import AlexaAPI

ALEX = {
    "personId": "amzn1.actor.person.oid.EXAMPLE1",
    "personFirstName": "Alex",
    "personType": "ADULT",
}
SAM = {
    "personId": "amzn1.actor.person.oid.EXAMPLE2",
    "personFirstName": "Sam",
    "personType": "CHILD",
}
UTTERANCE = "DOT:1.0/2026/01/02/03/DEVICE_UNSPECIFIED/04:05::TNIH_2V.example"


class FakeResponse:
    status = 200
    url = "https://www.amazon.ca/alexa-privacy/apd/rvh/customer-history-records-v2"
    text = ""

    def __init__(self, payload):
        self.payload = payload

    async def json(self, content_type=None):
        return self.payload


def record(
    *,
    top=None,
    transcript=None,
    response=None,
    profile=None,
    kind="GENERAL",
    utterance_id=UTTERANCE,
):
    """Return an RVH v2 record with persons at the given places."""
    items = [
        {
            "recordItemType": "ALEXA_RESPONSE",
            "utteranceId": utterance_id,
            "transcriptText": "It is noon",
            "personsInfo": response,
        },
        {
            "recordItemType": "CUSTOMER_TRANSCRIPT",
            "utteranceId": utterance_id,
            "transcriptText": "Alexa, what time is it",
            "personsInfo": transcript,
        },
    ]
    if profile is not None:
        items.append(
            {
                "recordItemType": "PROFILE",
                "utteranceId": None,
                "transcriptText": None,
                "personsInfo": profile,
            }
        )
    raw = {
        "recordKey": "customer#123#DOT#KITCHEN",
        "timestamp": 123,
        "utteranceType": kind,
        "voiceHistoryRecordItems": items,
    }
    if top is not ...:
        raw["personsInfo"] = top
    return raw


@pytest.fixture
def rvh(monkeypatch):
    login = SimpleNamespace(
        url="amazon.ca",
        email="test@example.com",
        csrf_token="csrf",
        csrf_token_created_at=int(time.time()),
        get_csrf_token=AsyncMock(return_value="fresh-csrf"),
    )
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    monkeypatch.setattr(AlexaAPI, "find_wake_word", AsyncMock(return_value="Alexa"))
    return login, request


async def normalize(rvh, raw):
    login, _ = rvh
    return await AlexaAPI._normalize_history_record(login, raw)


@pytest.mark.parametrize(
    "places",
    [
        {"top": [ALEX]},
        {"transcript": [ALEX]},
        {"response": [ALEX]},
        {"profile": [ALEX]},
        {"top": [ALEX], "transcript": [ALEX], "profile": [ALEX]},
    ],
)
async def test_one_person_wherever_amazon_puts_it(rvh, places):
    assert (await normalize(rvh, record(**places)))["personsInfo"] == [ALEX]


async def test_order_is_top_level_then_transcript_then_items_then_profile(rvh):
    third = dict(SAM, personId="amzn1.actor.person.oid.EXAMPLE3")
    fourth = dict(SAM, personId="amzn1.actor.person.oid.EXAMPLE4")
    raw = record(top=[ALEX], response=[third], transcript=[SAM], profile=[fourth])
    persons = (await normalize(rvh, raw))["personsInfo"]
    assert persons == [ALEX, SAM, third, fourth]


async def test_two_different_persons_are_both_kept(rvh):
    raw = record(top=[ALEX], transcript=[SAM])
    assert (await normalize(rvh, raw))["personsInfo"] == [ALEX, SAM]


@pytest.mark.parametrize(
    "value",
    [None, ..., [], "ADULT", {"personId": "x"}, [None, "Alex", 3, []]],
)
async def test_missing_or_malformed_persons_give_empty_list(rvh, value):
    raw = record(top=value, transcript=value if value is not ... else None)
    assert (await normalize(rvh, raw))["personsInfo"] == []


async def test_person_without_id_is_kept_and_duplicates_removed(rvh):
    nameless = {"personFirstName": "Sam", "personType": "CHILD"}
    raw = record(top=[nameless, nameless, ALEX], transcript=[ALEX, {"personId": ""}])
    assert (await normalize(rvh, raw))["personsInfo"] == [
        {"personId": None, "personFirstName": "Sam", "personType": "CHILD"},
        ALEX,
    ]


async def test_unknown_fields_and_values_pass_through_unchanged(rvh):
    future = {
        "personId": "amzn1.actor.person.oid.EXAMPLE5",
        "personFirstName": "Ålex",
        "personType": "TEEN",
        "extra": "dropped",
    }
    assert (await normalize(rvh, record(top=[future])))["personsInfo"] == [
        {
            "personId": "amzn1.actor.person.oid.EXAMPLE5",
            "personFirstName": "Ålex",
            "personType": "TEEN",
        }
    ]


async def test_utterance_id_is_passed_through_when_present(rvh):
    assert (await normalize(rvh, record()))["utteranceId"] == UTTERANCE
    assert "utteranceId" not in await normalize(rvh, record(utterance_id=None))


async def test_arbitration_record_keeps_person_but_stays_unusable(rvh):
    normalized = await normalize(rvh, record(top=[SAM], kind="DEVICE_ARBITRATION"))
    assert normalized["personsInfo"] == [SAM]
    assert not AlexaAPI._is_usable_history_activity(normalized)


async def test_existing_keys_are_unchanged(rvh):
    normalized = await normalize(rvh, record(top=[ALEX], transcript=[ALEX]))
    assert normalized["description"] == {"summary": "what time is it"}
    assert normalized["alexaResponse"] == "It is noon"
    assert normalized["deviceSerialNumber"] == "KITCHEN"
    assert normalized["deviceType"] == "DOT"
    assert normalized["creationTimestamp"] == 123
    assert normalized["conversionDetails"]["CUSTOMER_TRANSCRIPT"][0]["personsInfo"] == [
        ALEX
    ]


def test_helper_reads_records_from_older_versions():
    """A record normalized before personsInfo existed is rebuilt from items."""
    older = {
        "deviceSerialNumber": "KITCHEN",
        "conversionDetails": {
            "PROFILE": [{"recordItemType": "PROFILE", "personsInfo": [SAM]}],
            "CUSTOMER_TRANSCRIPT": [
                {"recordItemType": "CUSTOMER_TRANSCRIPT", "personsInfo": [ALEX]}
            ],
        },
    }
    assert AlexaAPI.history_record_persons(older) == [ALEX, SAM]


@pytest.mark.parametrize(
    "value",
    [
        None,
        "record",
        {},
        {"conversionDetails": None},
        {"conversionDetails": {"PROFILE": "x"}},
        {"personsInfo": None},
    ],
)
def test_helper_never_raises(value):
    assert AlexaAPI.history_record_persons(value) == []


def test_helper_prefers_the_normalized_list():
    normalized = {
        "personsInfo": [SAM],
        "conversionDetails": {"PROFILE": [{"personsInfo": [ALEX]}]},
    }
    assert AlexaAPI.history_record_persons(normalized) == [SAM]


async def test_last_device_serial_includes_persons(rvh):
    login, request = rvh
    request.return_value = FakeResponse(
        {"customerHistoryRecords": [record(top=[SAM])], "encodedRequestToken": None}
    )
    assert await AlexaAPI.get_last_device_serial(login) == {
        "serialNumber": "KITCHEN",
        "timestamp": 123,
        "summary": "what time is it",
        "response": "It is noon",
        "personsInfo": [SAM],
    }


async def test_names_and_ids_are_not_logged(rvh, caplog):
    login, request = rvh
    request.return_value = FakeResponse(
        {
            "customerHistoryRecords": [record(top=[ALEX], transcript=[SAM])],
            "encodedRequestToken": None,
        }
    )
    with caplog.at_level(logging.DEBUG, logger="alexapy"):
        await AlexaAPI.get_last_device_serial(login)
    text = caplog.text
    assert "ADULT:****PLE1" in text
    assert not re.search(r"\b(Alex|Sam)\b", text)
    for person_id in (ALEX["personId"], SAM["personId"]):
        assert person_id not in text
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (ALEX, "ADULT:****PLE1"),
        ({"personType": "CHILD"}, "CHILD:****"),
        ({"personId": "amzn1.actor.person.oid.EXAMPLE2"}, "UNKNOWN:****PLE2"),
        (None, ""),
    ],
)
def test_hide_person(info, expected):
    assert hide_person(info) == expected
    assert "Alex" not in hide_person(info)
