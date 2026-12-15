"""Python Package for controlling Alexa devices (echo dot, etc) programmatically.

SPDX-License-Identifier: Apache-2.0

API access.

For more details about this api, please refer to the documentation at
https://gitlab.com/keatontaylor/alexapy
"""

import asyncio
import contextlib
import datetime
import json
import logging
import math
import random
import time
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from json.decoder import JSONDecodeError
from types import NoneType
from typing import Any, ClassVar, Literal

import backoff
from aiohttp import ClientConnectionError, ClientResponse, ClientTimeout
from yarl import URL

from .alexalogin import AlexaLogin
from .const import (
    ALEXA_API_BASE,
    ALEXA_ENDPOINT_GROUP_ACI_PREFIX,
    DEFAULT_LOCALE,
    GQL_CREATE_DEVICE_GROUP,
    GQL_DELETE_DEVICE_GROUP,
    GQL_DEVICE_GROUPS,
    GQL_FORGET_ENDPOINT,
    GQL_MULTIROOM_SPACES,
    GQL_RENAME_DEVICE_GROUP,
    GQL_REPLACE_DEVICE_GROUP_MEMBERS,
    GQL_SET_ENDPOINT_ENABLEMENT,
    GQL_SET_ENDPOINT_FRIENDLY_NAME,
    GQL_SMARTHOME_QUERY,
    GQL_SMARTHOME_QUERY_LEGACY,
    LIST_ITEMS_PER_REQUEST,
    LIST_ITEMS_REQUEST_FAILED,
    LIST_MARKETPLACE_IDS,
    LOCALE_KEY,
    LOGIN_APP_VERSION,
    MULTIROOM_DEVICE_CLUSTER_TYPE,
    MULTIROOM_GROUP_DRAFT_ID,
    MULTIROOM_GROUP_MAX_MEMBERS,
    MULTIROOM_MUSIC_GROUP_TYPE,
    SKILLS_STORE_ACCEPT,
)
from .errors import (
    AlexapyConnectionError,
    AlexapyLoginCloseRequested,
    AlexapyLoginError,
    AlexapyTooManyRequestsError,
)
from .helpers import (
    _catch_all_exceptions,
    get_json_value,
    hide_email,
    hide_person,
    hide_serial,
)
from .request import RequestProfile, send_request
from .smart_home_state import (
    ENDPOINT_FEATURES_QUERY,
    SET_ENDPOINT_FEATURES_MUTATION,
    endpoint_entity_ids,
    feature_states,
    mutation_acknowledged,
)

_LOGGER = logging.getLogger(__name__)
_ENDPOINT_STATE_BATCH_SIZE = 20
_ENDPOINT_STATE_TIMEOUT = 8.0


@dataclass(frozen=True)
class HistoryContinuation:
    """Opaque, in-memory RVH cursor bound to one login/session and query."""

    start_time: int
    end_time: int
    max_record_size: int
    _login: object = field(repr=False)
    _session: object = field(repr=False)
    _domain: str = field(repr=False)
    _account: str = field(repr=False)
    _token: str = field(repr=False)
    _seen: frozenset[str] = field(repr=False)


@dataclass(frozen=True)
class HistoryPage:
    """Normalized page: success has a cursor, exhausted is final, error is incomplete.

    Transport authentication/rate-limit exceptions and cancellation propagate.
    Cursors must not be persisted or logged and must be discarded on reload.
    """

    records: list[dict[str, Any]]
    status: Literal["success", "exhausted", "error"]
    continuation: HistoryContinuation | None = None
    error: str | None = None


def _min_expo_wait(min_wait: float):
    """Exponential backoff with a specified minimum wait time."""

    def f(*args, **kwargs):
        gen = backoff.expo(*args, **kwargs)
        while True:
            v = next(gen, None)
            # _LOGGER.debug("_min_expo_wait: next(gen) was %s", v)
            v = min_wait if v is None else max(min_wait, v)
            # _LOGGER.debug("_min_expo_wait: returning %s",v)
            yield v

    return f


@dataclass(frozen=True, repr=False)
class _CalendarEventKey:
    """Identify one calendar event; the default repr shows none of the values."""

    event_id: str
    calendar_id: str
    account_id: str


class AlexaAPI:
    """Class for accessing a specific Alexa device using rest API.

    Args:
    device (AlexaClient): Instance of an AlexaClient to access
    login (AlexaLogin): Successfully logged in AlexaLogin

    """

    devices: ClassVar[dict[str, Any]] = {}
    wake_words: ClassVar[dict[str, Any]] = {}
    _gql_legacy_accounts: ClassVar[set[str]] = set()
    _sequence_queue: ClassVar[dict[Any, list[dict[Any, Any]]]] = {}
    _sequence_lock: ClassVar[dict[Any, asyncio.Lock]] = {}
    # Group changes read the groups and write back, so the changes of one
    # account must not overlap, see _appliance_group_lock().
    _appliance_group_locks: ClassVar[dict[str, asyncio.Lock]] = {}

    def __init__(self, device, login: AlexaLogin):
        """Initialize Alexa device."""
        self._device = device
        self._login = login
        self._session = login.session
        self._url: str = "https://alexa." + login.url
        self._login._headers["Referer"] = f"{self._url}/spa/index.html"
        AlexaAPI._sequence_queue[self._login.email] = []
        AlexaAPI._sequence_lock[self._login.email] = asyncio.Lock()
        try:
            csrf = self._login._get_cookies_from_session()["csrf"]
            self._login._headers["csrf"] = csrf.value
        except KeyError as ex:
            _LOGGER.warning(
                (
                    "AlexaLogin session is missing required token: %s "
                    "This may result in authorization errors, please report if unable to login"  # noqa: E501
                ),
                ex,
            )

    def update_login(self, login: AlexaLogin) -> bool:
        """Update Login if it has changed.

        Args
            login (AlexaLogin): AlexaLogin to check

        Returns
            bool: True if change detected

        """
        if login != self._login or login.session != self._session:
            _LOGGER.debug(
                "%s: New Login %s detected; replacing %s",
                hide_email(login.email),
                login,
                self._login,
            )
            self._login = login
            self._session = login.session
            self._url: str = "https://alexa." + login.url
            self._login._headers["Referer"] = f"{self._url}/spa/index.html"
            try:
                csrf = self._login._get_cookies_from_session()["csrf"]
                self._login._headers["csrf"] = csrf.value
            except KeyError as ex:
                if login.status and login.status.get("login_successful"):
                    _LOGGER.warning(
                        (
                            "AlexaLogin session is missing required token: %s "
                            "This may result in authorization errors, please report"
                        ),
                        ex,
                    )
            return True
        return False

    @staticmethod
    async def _get_alexa_api_base(login: AlexaLogin) -> str:
        """Return the base URL for the Alexa REST API (e.g. https://na-api-alexa.amazon.com)."""
        # Cached?
        cached = getattr(login, "_alexa_api_url", None)
        if cached:
            _LOGGER.debug(
                "%s: Returning cached url: %s", hide_email(login.email), cached
            )
            return cached

        session = login.session
        if session.closed:
            raise AlexapyLoginError("Session is closed")

        # Try /api/endpoints on the web host, e.g. https://alexa.amazon.ca/api/endpoints
        # login.url is usually 'amazon.ca' or 'amazon.com'
        endpoints_url = URL(f"https://alexa.{login.url}/api/endpoints")

        try:
            resp = await send_request(
                session, "get", endpoints_url, login, RequestProfile.DISCOVERY
            )
            text = await resp.text()
            _LOGGER.debug(
                "%s: /api/endpoints GET %s returned %s:%s:%s",
                hide_email(login.email),
                endpoints_url,
                resp.status,
                resp.reason,
                resp.content_type,
            )
            if resp.status == 200:
                try:
                    data = json.loads(text)
                    api_url = (
                        data.get("websiteApiUrl") if isinstance(data, dict) else None
                    )
                    if isinstance(api_url, str) and api_url.rstrip("/"):
                        login._alexa_api_url = api_url.rstrip("/")
                        _LOGGER.debug(
                            "%s: Using websiteApiUrl from /api/endpoints: %s",
                            hide_email(login.email),
                            api_url,
                        )
                        return login._alexa_api_url
                    else:
                        _LOGGER.debug(
                            "%s: Unable to extract websiteApiUrl from /api/endpoints",
                            hide_email(login.email),
                        )
                except ValueError:
                    _LOGGER.debug(
                        "%s: /api/endpoints returned invalid JSON",
                        hide_email(login.email),
                    )
        except ClientConnectionError as exc:
            _LOGGER.debug(
                "%s: /api/endpoints connection error: %s",
                hide_email(login.email),
                exc,
            )

        # Fallback: use region-based default, then web host as last resort
        domain = getattr(login, "url", "")  # e.g. 'amazon.ca'
        suffix = domain.lower().removeprefix("amazon")
        api_base = ALEXA_API_BASE.get(suffix)
        if not api_base:
            api_base = f"https://alexa.{domain}"

        login._alexa_api_url = api_base.rstrip("/")
        _LOGGER.debug(
            "%s: Falling back to default alexa API base: %s",
            hide_email(login.email),
            login._alexa_api_url,
        )
        return login._alexa_api_url

    @classmethod
    async def _process_response(
        cls, response: ClientResponse, login: AlexaLogin
    ) -> ClientResponse | None:
        """Process a response from _request or static_request.

        Args:
            ClientResponse (response): Response from _request

        Returns:
            None | ClientResponse: Response from server
        """
        if login.stats:
            login.stats["api_calls"] += 1
            _LOGGER.debug("api_calls: %s", login.stats["api_calls"])
        if response.status == 401:
            if login.status:
                login.status["login_successful"] = False
            raise AlexapyLoginError(response.reason)
        if response.status == 429:
            raise AlexapyTooManyRequestsError(response.reason)
        if response.status >= 400:
            _LOGGER.debug("Returning None due to status: %s", response.status)
            return None
        return response

    @staticmethod
    async def _refresh_csrf_overrides(
        login: AlexaLogin, url: URL, headers: dict[str, str] | None
    ) -> dict[str, str] | None:
        """Rebuild endpoint-specific CSRF overrides after reauthentication."""
        if not headers:
            return headers

        refreshed = headers.copy()
        for name in headers:
            if name.lower() == "anti-csrftoken-a2z":
                token = await login.get_csrf_token()
            elif name.lower() == "x-amzn-csrf":
                cookies = login._get_cookies_from_session(url.host or "")
                cookie = cookies.get("ft-panda-csrf-token")
                token = cookie.value if cookie else None
            else:
                continue

            if token:
                refreshed[name] = token
            else:
                # Let the rebuilt session supply any current header value.
                refreshed.pop(name)

        return refreshed

    @backoff.on_exception(
        _min_expo_wait(random.uniform(0.5, 1.5)),
        (AlexapyTooManyRequestsError, AlexapyConnectionError, ClientConnectionError),
        max_time=90,
        max_tries=10,
        jitter=None,
        # factor = 2,
        logger=__name__,
    )
    async def _request(
        self,
        method: str,
        uri: str,
        data: dict[str, str] | None = None,
        query: dict[str, str | int] | None = None,
    ) -> ClientResponse | None:
        await self._login._refresh_session_if_expired()
        if method == "get":
            if query and not query.get("_"):
                query["_"] = math.floor(time.time() * 1000)
            elif query is None:
                query = {"_": math.floor(time.time() * 1000)}
        url: URL = URL(self._url + uri).update_query(query)
        _LOGGER.debug(
            "%s: Trying %s: %s : with uri: %s data %s query %s",
            hide_email(self._login.email),
            method,
            url,
            uri,
            data,
            query,
        )
        if self._login.close_requested:
            _LOGGER.debug(
                "%s: Login object has been asked to close; ignoring %s request to %s with %s %s",  # noqa: E501
                hide_email(self._login.email),
                method,
                uri,
                data,
                query,
            )
            raise AlexapyLoginCloseRequested()
        if self._login.status and not self._login.status.get("login_successful"):
            _LOGGER.debug(
                "%s:Login error detected; ignoring %s request to %s with %s %s",
                hide_email(self._login.email),
                method,
                uri,
                data,
                query,
            )
            raise AlexapyLoginError("Login error detected; not contacting API")
        if self._session and self._session.closed:
            raise AlexapyLoginError("Session is closed")
        response = await send_request(
            self._session, method, url, self._login, RequestProfile.WEB_API, data=data
        )
        _LOGGER.debug(
            "%s: %s: %s returned %s:%s:%s",
            hide_email(self._login.email),
            response.request_info.method,
            response.request_info.url,
            response.status,
            response.reason,
            response.content_type,
        )
        return await self._process_response(response, self._login)

    async def _post_request(
        self,
        uri: str,
        data: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> ClientResponse | None:
        return await self._request("post", uri, data, query)

    async def _put_request(
        self,
        uri: str,
        data: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> ClientResponse | None:
        return await self._request("put", uri, data, query)

    async def _get_request(
        self,
        uri: str,
        data: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> ClientResponse | None:
        return await self._request("get", uri, data, query)

    async def _del_request(
        self,
        uri: str,
        data: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> ClientResponse | None:
        return await self._request("delete", uri, data, query)

    @staticmethod
    @backoff.on_exception(
        _min_expo_wait(random.uniform(0.8, 1.8)),
        (AlexapyTooManyRequestsError, AlexapyConnectionError, ClientConnectionError),
        max_time=120,
        max_tries=10,
        jitter=None,
        # factor = 2,
        logger=__name__,
    )
    async def _static_request(
        method: str,
        login: AlexaLogin,
        uri: str,
        data: dict[str, str | dict] | None = None,
        additional_headers: dict[str, str] | None = None,
        query: dict[str, str | int] | None = None,
        sub_domain: str = "alexa",
        with_status: bool = False,
        use_discovered_api_base: bool = False,
    ) -> tuple[int, ClientResponse] | ClientResponse | None:
        await login._refresh_session_if_expired()
        session = login.session
        base_url = (
            await AlexaAPI._get_alexa_api_base(login)
            if use_discovered_api_base
            else "https://" + sub_domain + "." + login.url
        )
        url: URL = URL(base_url + uri).update_query(query)
        # _LOGGER.debug("%s: %s: Trying static %s: %s : with uri: %s data %s query %s",
        #                hide_email(login.email)
        #                method,
        #                url,
        #                uri,
        #                data,
        #                query,
        #            )
        if login.close_requested:
            _LOGGER.debug(
                "%s: Login object has been asked to close; ignoring %s request to %s with %s %s",  # noqa: E501
                hide_email(login.email),
                method,
                uri,
                data,
                query,
            )
            raise AlexapyLoginCloseRequested()
        if login.status and not login.status.get("login_successful"):
            _LOGGER.debug(
                "%s: Login error detected; ignoring %s request to %s with %s %s",
                hide_email(login.email),
                method,
                uri,
                data,
                query,
            )
            raise AlexapyLoginError("Login error detected; not contacting API")
        if session and session.closed:
            raise AlexapyLoginError("Session is closed")
        profile = (
            RequestProfile.WEB_API
            if sub_domain == "alexa" or use_discovered_api_base
            else RequestProfile.AUXILIARY_API
        )
        response = await send_request(
            session,
            method,
            url,
            login,
            profile,
            data=data,
            overrides=additional_headers,
        )
        _LOGGER.debug(
            "%s: static %s %s returned %s:%s:%s",
            hide_email(login.email),
            response.request_info.method,
            response.request_info.url,
            response.status,
            response.reason,
            response.content_type,
        )

        session_verified = response.status == 401 and await login.test_loggedin()
        if session_verified:
            additional_headers = await AlexaAPI._refresh_csrf_overrides(
                login, url, additional_headers
            )
            response = await send_request(
                login.session,
                method,
                url,
                login,
                profile,
                data=data,
                overrides=additional_headers,
            )
            _LOGGER.debug(
                "Error 401, retried once request: %s: static %s: %s returned %s:%s:%s",
                hide_email(login.email),
                response.request_info.method,
                response.request_info.url,
                response.status,
                response.reason,
                response.content_type,
            )

        # ★★★ Error body logger + basic throttling retry ★★★
        if response.status >= 400:
            try:
                body = await response.text()
            except Exception:
                body = "<unable to read body>"

            _LOGGER.debug(
                "HTTP static %s %s returned %s:%s; content_type=%s, body: %s",
                hide_email(login.email),
                response.request_info.url,
                response.status,
                response.reason,
                response.content_type,
                hide_serial(body),
            )

            # Simple, alexa-remote-style throttle handling
            if (
                response.status in (400, 429)
                and isinstance(body, str)
                and any(
                    marker in body
                    for marker in (
                        "Rate exceeded",
                        "ThrottlingException",
                        "Too many requests",
                    )
                )
                and not getattr(login, "_rate_retry_inflight", False)
            ):
                # Choose a delay similar to alexa-remote.js
                delay = random.uniform(10.0, 13.0)
                if "Too many requests" in body:
                    delay += 20.0 + random.uniform(0.0, 30.0)

                _LOGGER.debug(
                    "%s: Throttled (%s); retrying static %s %s once in %.1fs",
                    hide_email(login.email),
                    body,
                    method,
                    url,
                    delay,
                )

                # Prevent concurrent mass retries on the same login
                login._rate_retry_inflight = True
                try:
                    await asyncio.sleep(delay)
                    return await AlexaAPI._static_request(
                        method,
                        login,
                        uri,
                        data=data,
                        additional_headers=additional_headers,
                        query=query,
                        sub_domain=sub_domain,
                        with_status=with_status,
                        use_discovered_api_base=use_discovered_api_base,
                    )
                finally:
                    login._rate_retry_inflight = False

        if use_discovered_api_base and session_verified and response.status == 401:
            # The login was just verified, so only this API host rejects the
            # request. Report a failure without marking the whole login failed.
            _LOGGER.debug(
                "%s: Discovered API host rejected a verified login",
                hide_email(login.email),
            )
            return None

        if with_status:
            if response.status == 401:
                # A 401 that survives the retry is a login failure, not a status.
                return await AlexaAPI._process_response(response, login)
            if login.stats:
                login.stats["api_calls"] += 1
            return response.status, response
        return await AlexaAPI._process_response(response, login)

    @_catch_all_exceptions
    async def run_behavior(
        self,
        node_data,
        queue_delay: float = 1.5,
    ) -> None:
        """Queue node_data for running a behavior in sequence.

        Amazon sequences and routines are based on node_data.

        Args:
            node_data (dict, list of dicts): The node_data to run.
            queue_delay (float, optional): The number of seconds to wait
                                          for commands to queue together.
                                          Defaults to 1.5.
                                          Must be positive.

        """
        sequence_json: dict[Any, Any] = {
            "@type": "com.amazon.alexa.behaviors.model.Sequence",
            "startNode": node_data,
        }
        if queue_delay is None:
            queue_delay = 1.5
        if queue_delay > 0:
            sequence_json["startNode"] = {
                "@type": "com.amazon.alexa.behaviors.model.SerialNode",
                "nodesToExecute": [],
            }
            async with AlexaAPI._sequence_lock[self._login.email]:
                if AlexaAPI._sequence_queue[self._login.email]:
                    last_node = AlexaAPI._sequence_queue[self._login.email][-1]
                    new_node = node_data
                    if node_data and isinstance(node_data, list):
                        new_node = node_data[0]
                    if (
                        last_node.get("operationPayload", {}).get("deviceSerialNumber")
                        and new_node.get("operationPayload", {}).get(
                            "deviceSerialNumber"
                        )
                    ) and last_node.get("operationPayload", {}).get(
                        "deviceSerialNumber"
                    ) != new_node.get("operationPayload", {}).get("deviceSerialNumber"):
                        _LOGGER.debug(
                            "%s: Creating Parallel node",
                            hide_email(self._login.email),
                        )
                        sequence_json["startNode"]["@type"] = (
                            "com.amazon.alexa.behaviors.model.ParallelNode"
                        )
                if isinstance(node_data, list):
                    AlexaAPI._sequence_queue[self._login.email].extend(node_data)
                else:
                    AlexaAPI._sequence_queue[self._login.email].append(node_data)
                items = len(AlexaAPI._sequence_queue[self._login.email])
                old_sequence: list[dict[Any, Any]] = AlexaAPI._sequence_queue[
                    self._login.email
                ]
            await asyncio.sleep(queue_delay)
            async with AlexaAPI._sequence_lock[self._login.email]:
                if (
                    items == len(AlexaAPI._sequence_queue[self._login.email])
                    and old_sequence == AlexaAPI._sequence_queue[self._login.email]
                ):
                    sequence_json["startNode"]["nodesToExecute"].extend(
                        AlexaAPI._sequence_queue[self._login.email]
                    )
                    AlexaAPI._sequence_queue[self._login.email] = []
                    _LOGGER.debug(
                        "%s: Creating sequence for %s items",
                        hide_email(self._login.email),
                        items,
                    )
                else:
                    _LOGGER.debug(
                        "%s: Queue changed while waiting %s seconds",
                        hide_email(self._login.email),
                        queue_delay,
                    )
                    return
        data = {
            "behaviorId": "PREVIEW",
            "sequenceJson": json.dumps(sequence_json),
            "status": "ENABLED",
        }
        _LOGGER.debug(
            "%s: Running behavior with data: %s",
            hide_email(self._login.email),
            json.dumps(data),
        )
        await self._post_request("/api/behaviors/preview", data=data)

    @_catch_all_exceptions
    async def send_sequence(
        self,
        sequence: str,
        customer_id: str | None = None,
        queue_delay: float = 1.5,
        extra: dict[Any, Any] | None = None,
        **kwargs,
    ) -> None:
        """Send sequence command.

        This allows some programmatic control of Echo device using the behaviors
        API and is the basis of play_music, send_announcement, and send_tts.

        Args:
            sequence (string): The Alexa sequence.  Supported list below.
            customer_id (string): CustomerId to use for authorization. When none
                                 specified this defaults to the logged in user. Used
                                 with households where others may have their own
                                 music.
            queue_delay (float, optional): The number of seconds to wait
                                        for commands to queue together.
                                        Defaults to 1.5.
                                        Must be positive.
            extra (Dict): Extra dictionary array; functionality undetermined
            **kwargs : Each named variable must match a recognized Amazon variable
                       within the operationPayload. Please see examples in
                       play_music, send_announcement, and send_tts.
                       Variables with value None are removed from the operationPayload.
                       Variables prefixed with ``root_`` will be added to the root node instead.

        Supported sequences::

            Alexa.Weather.Play
            Alexa.Traffic.Play
            Alexa.FlashBriefing.Play
            Alexa.GoodMorning.Play
            Alexa.GoodNight.Play
            Alexa.SingASong.Play
            Alexa.TellStory.Play
            Alexa.FunFact.Play
            Alexa.Joke.Play
            Alexa.CleanUp.Play
            Alexa.Music.PlaySearchPhrase
            Alexa.Calendar.PlayTomorrow
            Alexa.Calendar.PlayToday
            Alexa.Calendar.PlayNext
            https://github.com/custom-components/alexa_media_player/wiki#sequence-commands-versions--100

        """  # noqa: E501
        extra = extra or {}
        operation_payload = {
            "deviceType": self._device._device_type,
            "deviceSerialNumber": self._device.device_serial_number,
            "locale": (
                self._device._locale if self._device._locale else DEFAULT_LOCALE
            ),
            "customerId": (
                self._login.customer_id if customer_id is None else customer_id
            ),
        }
        root_node = {}
        if kwargs is not None:
            operation_payload.update(kwargs)
            for key, value in kwargs.items():
                if value is None:  # remove null keys
                    operation_payload.pop(key)
                elif isinstance(value, str) and value.startswith("root_"):
                    operation_payload.pop(key)
                    root_node[key] = value[5:]
            if kwargs.get("devices"):
                operation_payload.pop("deviceType")
                operation_payload.pop("deviceSerialNumber")
        node_data = {
            "@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
            "type": sequence,
            "operationPayload": operation_payload,
        }
        node_data.update(root_node)
        await self.run_behavior(node_data, queue_delay=queue_delay)

    @_catch_all_exceptions
    async def run_skill(
        self,
        skill_id: str,
        customer_id: str | None = None,
        queue_delay: float = 0,
    ) -> None:
        """Run Alexa skill.

        This allows running of defined Alexa skill.

        Args:
            skill_id (string): The full skill id.
            customer_id (string): CustomerId to use for authorization. When none
                             specified this defaults to the logged in user. Used
                             with households where others may have their own
                             music.
            queue_delay (float, optional): The number of seconds to wait
                                        for commands to queue together.
                                        Defaults to 1.5.
                                        Must be positive.

        """
        operation_payload = {
            "targetDevice": {
                "deviceType": self._device._device_type,
                "deviceSerialNumber": self._device.device_serial_number,
            },
            "locale": (
                self._device._locale if self._device._locale else DEFAULT_LOCALE
            ),
            "customerId": (
                self._login.customer_id if customer_id is None else customer_id
            ),
            "connectionRequest": {
                "uri": "connection://AMAZON.Launch/" + skill_id,
                "input": {},
            },
        }
        node_data = {
            "@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
            "type": "Alexa.Operation.SkillConnections.Launch",
            "operationPayload": operation_payload,
        }
        await self.run_behavior(node_data, queue_delay=queue_delay)

    @_catch_all_exceptions
    async def run_custom(
        self,
        text: str,
        customer_id: str | None = None,
        queue_delay: float = 0,
        extra: dict[Any, Any] | None = None,
    ) -> None:
        """Run Alexa skill.

        This allows running exactly what you can say to alexa.

        Args:
            text (string): The full text you want alexa to execute.
            customer_id (string): CustomerId to use for authorization. When none
                             specified this defaults to the logged in user. Used
                             with households where others may have their own
                             music.
            queue_delay (float, optional): The number of seconds to wait
                                        for commands to queue together.
                                        Defaults to 1.5.
                                        Must be positive.
            extra (Dict): Extra dictionary array; functionality undetermined

        """
        extra = extra or {}
        await self.send_sequence(
            "Alexa.TextCommand",
            skillId="amzn1.ask.1p.tellalexa",
            text=text,
            queue_delay=queue_delay,
        )

    @_catch_all_exceptions
    async def run_routine(
        self,
        utterance: str,
        customer_id: str | None = None,
        queue_delay: float = 1.5,
    ) -> None:
        """Run Alexa automation routine.

        This allows running of defined Alexa automation routines.

        Args:
            utterance (string):
                The Alexa routine name or its voice utterance to run the routine.
            customer_id (string):
                CustomerId to use for authorization.
                When none specified this defaults to the logged in user.
                Used with households where others may have their own music.
            queue_delay (float, optional):
                The number of seconds to wait for commands to queue together.
                Defaults to 1.5.
                Must be positive.

        """

        def _populate_device_info(node) -> None:
            """Walk node structure and replace ALEXA_CURRENT_* placeholders."""
            if node is None:
                return

            if isinstance(node, list):
                for item in node:
                    _populate_device_info(item)
                return

            if not isinstance(node, dict):
                return

            if node.get("deviceType") == "ALEXA_CURRENT_DEVICE_TYPE":
                node["deviceType"] = self._device._device_type
            if node.get("deviceSerialNumber") == "ALEXA_CURRENT_DSN":
                node["deviceSerialNumber"] = self._device.device_serial_number
            if node.get("locale") == "ALEXA_CURRENT_LOCALE":
                node["locale"] = self._device._locale or DEFAULT_LOCALE

            for v in node.values():
                if isinstance(v, (dict, list)):
                    _populate_device_info(v)

        # Fetch automations (routines)
        if not (automations := await AlexaAPI.get_automations(self._login)):
            return

        utterance_cf = utterance.casefold()
        automation_id = None
        sequence = None

        for automation in automations:
            if not isinstance(automation, dict):
                continue

            # 1) Name match first (covers device-trigger routines)
            if (
                isinstance(name := automation.get("name"), str)
                and name.casefold() == utterance_cf
            ):
                automation_id = automation.get("automationId")
                seq = automation.get("sequence")
                sequence = seq if isinstance(seq, dict) else None
                break

            # 2) Fallback: spoken utterance match (CustomUtterance only)
            if not (
                isinstance(triggers := automation.get("triggers"), list)
                and triggers
                and isinstance(triggers[0], dict)
                and triggers[0].get("type") == "CustomUtterance"
                and isinstance(payload := triggers[0].get("payload"), dict)
            ):
                continue

            if (
                isinstance(u := payload.get("utterance"), str)
                and u.casefold() == utterance_cf
            ) or (
                isinstance(utterances := payload.get("utterances"), list)
                and any(
                    isinstance(x, str) and x.casefold() == utterance_cf
                    for x in utterances
                )
            ):
                automation_id = automation.get("automationId")
                seq = automation.get("sequence")
                sequence = seq if isinstance(seq, dict) else None
                break

        if automation_id is None or sequence is None:
            _LOGGER.debug(
                "%s: No routine found for %s",
                hide_email(self._login.email),
                utterance,
            )
            return

        if not isinstance(start_node := sequence.get("startNode"), dict):
            _LOGGER.debug(
                "%s: Routine %s found for %s, but sequence.startNode is "
                "missing/invalid",
                hide_email(self._login.email),
                automation_id,
                utterance,
            )
            return

        _populate_device_info(start_node)

        nodes = start_node.get("nodesToExecute")
        await self.run_behavior(
            nodes if isinstance(nodes, list) else start_node,
            queue_delay=queue_delay,
        )

    @_catch_all_exceptions
    async def play_music(
        self,
        provider_id: str,
        search_phrase: str,
        customer_id: str | None = None,
        timer: int | None = None,
        queue_delay: float = 1.5,
        extra: dict[Any, Any] | None = None,
    ) -> None:
        """Play music based on search.

        Args:
            provider_id (str): Amazon music provider.
            search_phrase (str): Phrase to be searched for
            customer_id (Optional[str], optional): CustomerId to use for authorization. When none
                             specified this defaults to the logged in user. Used
                             with households where others may have their own
                             music.
            timer (Optional[int]): Number of seconds to play before stopping.
            queue_delay (float, optional): The number of seconds to wait
                                   for commands to queue together.
                                   Must be positive. Defaults to 1.5.
            extra (Dict): Extra dictionary array; functionality undetermined

        """  # noqa: E501
        extra = extra or {}
        customer_id = self._login.customer_id if customer_id is None else customer_id
        if timer:
            await self.send_sequence(
                "Alexa.Music.PlaySearchPhrase",
                customer_id=customer_id,
                searchPhrase=search_phrase,
                sanitizedSearchPhrase=search_phrase,
                musicProviderId=provider_id,
                waitTimeInSeconds=timer,
                queue_delay=queue_delay,
            )
        else:
            await self.send_sequence(
                "Alexa.Music.PlaySearchPhrase",
                customer_id=customer_id,
                searchPhrase=search_phrase,
                sanitizedSearchPhrase=search_phrase,
                musicProviderId=provider_id,
                queue_delay=queue_delay,
            )

    @_catch_all_exceptions
    async def play_sound(
        self,
        sound_string_id: str,
        customer_id: str | None = None,
        queue_delay: float = 1.5,
        extra: dict[Any, Any] | None = None,
    ) -> None:
        """Play Alexa sound."""
        extra = extra or {}
        await self.send_sequence(
            "Alexa.Sound",
            customer_id=self._login.customer_id if customer_id is None else customer_id,
            soundStringId=sound_string_id,
            skillId="amzn1.ask.1p.sound",
            queue_delay=queue_delay,
        )

    @_catch_all_exceptions
    async def stop(
        self,
        customer_id: str | None = None,
        queue_delay: float = 1.5,
        all_devices: bool = False,
    ) -> None:
        """Stop device playback.

        Keyword Arguments:
            customer_id {str} -- CustomerId issuing command (default: {None})
            queue_delay {float} -- The number of seconds to wait
                                   for commands to queue together.
                                   Must be positive.
                                   (default: {1.5})
            all_devices {bool} -- Whether all devices should be stopped (default: {False})

        """  # noqa: E501
        kwargs = {}

        if all_devices:
            kwargs["devices"] = (
                {
                    "deviceType": "ALEXA_ALL_DEVICE_TYPE",
                    "deviceSerialNumber": "ALEXA_ALL_DSN",
                },
            )
        else:
            kwargs["devices"] = [
                {
                    "deviceSerialNumber": self._device.device_serial_number,
                    "deviceType": self._device._device_type,
                },
            ]

        await self.send_sequence(
            "Alexa.DeviceControls.Stop",
            skillId="amzn1.ask.1p.alexadevicecontrols",
            customer_id=self._login.customer_id if customer_id is None else customer_id,
            queue_delay=queue_delay,
            **kwargs,
        )

    def process_targets(self, targets: list[str] | None = None) -> list[dict[str, str]]:
        """Process targets list to generate list of devices.

        Keyword Arguments
            targets {Optional[List[str]]} -- List of serial numbers
                (default: {[]})

        Returns
            List[Dict[str, str] -- List of device dicts

        """
        targets = targets or []
        devices = []
        if self._device._device_family == "WHA":
            # Build group of devices based off _cluster_members
            for dev in AlexaAPI.devices[self._login.email]:
                if dev["serialNumber"] in self._device._cluster_members:
                    devices.append(
                        {
                            "deviceSerialNumber": dev["serialNumber"],
                            "deviceTypeId": dev["deviceType"],
                        }
                    )
        elif targets and isinstance(targets, list):
            for dev in AlexaAPI.devices[self._login.email]:
                if dev["serialNumber"] in targets or dev["accountName"] in targets:
                    devices.append(
                        {
                            "deviceSerialNumber": dev["serialNumber"],
                            "deviceTypeId": dev["deviceType"],
                        }
                    )
        else:
            devices.append(
                {
                    "deviceSerialNumber": self._device.device_serial_number,
                    "deviceTypeId": self._device._device_type,
                }
            )
        return devices

    @_catch_all_exceptions
    async def send_tts(
        self,
        message: str,
        customer_id: str | None = None,
        targets: list[str] | None = None,
        queue_delay: float = 1.5,
    ) -> None:
        """Send message for TTS at speaker.

        This is the old method which used Alexa Simon Says which did not work
        for WHA. This will not beep prior to sending. send_announcement
        should be used instead.

        Args:
            message (string): The message to speak. For canned messages, the message
                                must start with `alexa.cannedtts.speak` as discovered
                                in the routines.
            customer_id (string): CustomerId to use for authorization. When none
                                 specified this defaults to the logged in user. Used
                                 with households where others may have their own
                                 music.
            targets (list(string)): WARNING: This is currently non functional due
                                    to Alexa's API and is only included for future
                                    proofing.
                                    List of serialNumber or accountName to send the
                                    tts to. Only those in this AlexaAPI
                                    account will be searched. If None, announce
                                    will be self.
            queue_delay (float, optional): The number of seconds to wait
                                              for commands to queue together.
                                              Defaults to 1.5.
                                              Must be positive.

        """
        if message.startswith("alexa.cannedtts.speak"):
            await self.send_sequence(
                "Alexa.CannedTts.Speak",
                customer_id=(
                    self._login.customer_id if customer_id is None else customer_id
                ),
                cannedTtsStringId=message,
                skillId="amzn1.ask.1p.saysomething",
                queue_delay=queue_delay,
            )
        else:
            target = {
                "customerId": (
                    self._login.customer_id if customer_id is None else customer_id
                ),
                "devices": self.process_targets(targets),
            }
            await self.send_sequence(
                "Alexa.Speak",
                customer_id=(
                    self._login.customer_id if customer_id is None else customer_id
                ),
                textToSpeak=message,
                target=target,
                skillId="amzn1.ask.1p.saysomething",
                queue_delay=queue_delay,
            )

    @_catch_all_exceptions
    async def send_announcement(
        self,
        message: str,
        method: str = "all",
        title: str = "Announcement",
        customer_id: str | None = None,
        targets: list[str] | None = None,
        queue_delay: float = 1.5,
        extra: dict[Any, Any] | None = None,
        *,
        display_body: str | None = None,
        all_devices: bool = False,
    ) -> None:
        """Send announcement to Alexa devices.

        This uses the AlexaAnnouncement and allows visual display on the Show.
        It will beep prior to speaking.

        Args:
            message (string): The message to speak or display.
            method (string): speak, show, or all
            title (string): title to display on Echo show
            customer_id (string): CustomerId to use for authorization. When none
                                 specified this defaults to the logged in user. Used
                                 with households where others may have their own
                                 music.
            targets (list(string)): List of serialNumber or accountName to send the
                                    announcement to. Only those in this AlexaAPI
                                    account will be searched. If None, announce
                                    will be self.
            queue_delay (float, optional): The number of seconds to wait
                                            for commands to queue together.
                                            Defaults to 1.5.
                                            Must be positive.
            extra (Dict): Extra dictionary array; functionality undetermined
            display_body (str, optional): Text to display instead of message.
                                          None uses message; an empty string is
                                          preserved. Ignored in speak-only mode.
            all_devices (bool): Target all announcement-enabled devices in the
                                account. Cannot be combined with explicit targets.

        """
        if all_devices and targets is not None:
            raise ValueError("all_devices cannot be combined with targets")
        extra = extra or {}
        display = (
            {"title": "", "body": ""}
            if method.lower() == "speak"
            else {
                "title": title,
                "body": message if display_body is None else display_body,
            }
        )
        speak = (
            {"type": "text", "value": ""}
            if method.lower() == "show"
            else {"type": "text", "value": message}
        )
        content = [
            {
                "locale": (
                    self._device._locale if self._device._locale else DEFAULT_LOCALE
                ),
                "display": display,
                "speak": speak,
            }
        ]
        target: dict[str, Any] = {
            "customerId": (
                self._login.customer_id if customer_id is None else customer_id
            ),
        }
        device_overrides: dict[str, Any] = {}
        if all_devices:
            # The routine editor represents All Devices by omitting target.devices.
            device_overrides = {"deviceType": None, "deviceSerialNumber": None}
        else:
            target["devices"] = self.process_targets(targets)
        await self.send_sequence(
            "AlexaAnnouncement",
            customer_id=self._login.customer_id if customer_id is None else customer_id,
            expireAfter="PT5S",
            content=content,
            target=target,
            skillId="amzn1.ask.1p.routines.messaging",
            queue_delay=queue_delay,
            **device_overrides,
        )

    @_catch_all_exceptions
    async def send_mobilepush(
        self,
        message: str,
        title: str = "AlexaAPI Message",
        customer_id: str | None = None,
        queue_delay: float = 1.5,
        extra: dict[Any, Any] | None = None,
    ) -> None:
        """Send mobile push to Alexa app.

        Push a message to mobile devices with the Alexa App. This probably
        should be a static method.

        Args:
            message (string): The message to push to the mobile device.
            title (string): Title for push notification
            customer_id (string): CustomerId to use for sending. When none
                                  specified this defaults to the logged in user.
            queue_delay (float, optional): The number of seconds to wait
                                            for commands to queue together.
                                            Defaults to 1.5.
                                            Must be positive.
            extra (Dict): Extra dictionary array; functionality undetermined

        """
        extra = extra or {}
        await self.send_sequence(
            "Alexa.Notifications.SendMobilePush",
            customer_id=(
                self._login.customer_id if customer_id is None else customer_id
            ),
            notificationMessage=message,
            alexaUrl="#v2/behaviors",
            title=title,
            skillId="amzn1.ask.1p.routines.messaging",
            queue_delay=queue_delay,
        )

    @_catch_all_exceptions
    async def send_dropin_notification(
        self,
        message: str,
        title: str = "AlexaAPI Dropin Notification",
        customer_id: str | None = None,
        queue_delay: float = 1.5,
        extra: dict[Any, Any] | None = None,
    ) -> None:
        """Send dropin notification to Alexa app for Alexa device.

        Push a message to mobile devices with the Alexa App. This can spawn a
        notification to drop in on a specific device.

        Args:
            message (string): The message to push to the mobile device.
            title (string): Title for push notification
            customer_id (string): CustomerId to use for sending. When none
                                  specified this defaults to the logged in user.
            queue_delay (float, optional): The number of seconds to wait
                                            for commands to queue together.
                                            Defaults to 1.5.
                                            Must be positive.
            extra (Dict): Extra dictionary array; functionality undetermined

        """
        extra = extra or {}
        await self.send_sequence(
            "Alexa.Notifications.DropIn",
            customer_id=(
                self._login.customer_id if customer_id is None else customer_id
            ),
            notificationMessage=message,
            alexaUrl="#v2/comms/conversation-list?showDropInDialog=true",
            title=title,
            skillId="root_amzn1.ask.1p.action.dropin",
            queue_delay=queue_delay,
            deviceType=None,
            deviceSerialNumber=None,
            locale=None,
        )

    async def set_media(self, data: dict[str, Any]) -> None:
        """Select the media player."""
        await self._post_request(
            "/api/np/command",
            data=data,
            query={
                "deviceSerialNumber": self._device.device_serial_number,
                "deviceType": self._device._device_type,
            },
        )

    @_catch_all_exceptions
    async def previous(self) -> None:
        """Play previous."""
        await self.set_media({"type": "PreviousCommand"})

    @_catch_all_exceptions
    async def next(self) -> None:
        """Play next."""
        await self.set_media({"type": "NextCommand"})

    @_catch_all_exceptions
    async def pause(self) -> None:
        """Pause."""
        await self.set_media({"type": "PauseCommand"})

    @_catch_all_exceptions
    async def play(self) -> None:
        """Play."""
        await self.set_media({"type": "PlayCommand"})

    @_catch_all_exceptions
    async def forward(self) -> None:
        """Fastforward."""
        await self.set_media({"type": "ForwardCommand"})

    @_catch_all_exceptions
    async def rewind(self) -> None:
        """Rewind."""
        await self.set_media({"type": "RewindCommand"})

    @_catch_all_exceptions
    async def set_volume(
        self,
        volume: float,
        customer_id: str | None = None,
        queue_delay: float = 1.5,
    ) -> None:
        """Set volume.

        Args:
            volume (float): The volume between 0 and 1.
            customer_id (string): CustomerId to use for sending. When none
                                  specified this defaults to the logged in user.
            queue_delay (float, optional): The number of seconds to wait
                                            for commands to queue together.
                                            Defaults to 1.5.
                                            Must be positive.

        """
        await self.send_sequence(
            "Alexa.DeviceControls.Volume",
            customer_id=(
                self._login.customer_id if customer_id is None else customer_id
            ),
            value=volume * 100,
            queue_delay=queue_delay,
        )

    @_catch_all_exceptions
    async def shuffle(self, setting: bool) -> None:
        """Shuffle.

        setting (string) : true or false
        """
        await self.set_media({"type": "ShuffleCommand", "shuffle": setting})

    @_catch_all_exceptions
    async def repeat(self, setting: bool) -> None:
        """Repeat.

        setting (string) : true or false
        """
        await self.set_media({"type": "RepeatCommand", "repeat": setting})

    @_catch_all_exceptions
    async def get_state(self) -> dict[str, Any] | None:
        """Get playing state."""
        response = await self._get_request(
            "/api/np/player",
            query={
                "deviceSerialNumber": self._device.device_serial_number,
                "deviceType": self._device._device_type,
                "screenWidth": 2560,
            },
        )
        response_json, *_ = await get_json_value(response, None, dict)
        return response_json

    @staticmethod
    @_catch_all_exceptions
    async def get_media_sessions(
        login: AlexaLogin, serial: str, device_type: str
    ) -> list[dict[str, Any]] | None:
        """Return the account's media sessions, as the Alexa app reads them.

        Unlike ``get_state``, which asks one device for its player, this lists
        every active or paused session of the account. It also covers sessions
        ``/api/np/player`` does not report, for example Audible books, for
        which that endpoint answers "No music adapter defined for
        MUSIC_SKILL#BOOKS". The device passed in only addresses the request;
        any Echo of the account returns the same list.

        Each session is returned as Amazon sends it. ``nowPlayingData`` holds
        ``playerState``, ``infoText``, ``mainArt``, ``provider`` and
        ``progress`` (milliseconds), and ``endpointList`` names the devices
        playing it by ``id.deviceSerialNumber``.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            serial (str): The serial number of any device of the account
            device_type (str): The device type of that device

        Returns:
            Optional[list[dict[str, Any]]]: The sessions, an empty list when
                nothing is playing, or None if the response was unavailable
                or malformed.

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/np/list-media-sessions",
            query={"deviceSerialNumber": serial, "deviceType": device_type},
        )
        sessions, valid = await get_json_value(response, "mediaSessionList", list)
        if not valid:
            return None
        return [session for session in sessions if isinstance(session, dict)]

    @_catch_all_exceptions
    async def get_wifi_details(self) -> dict[str, Any] | None:
        """Get wifi details."""
        response = await self._get_request(
            "/api/device-wifi-details",
            query={
                "deviceSerialNumber": self._device.device_serial_number,
                "deviceType": self._device._device_type,
            },
        )
        response_json, *_ = await get_json_value(response, None, dict)
        return response_json

    @_catch_all_exceptions
    async def set_dnd_state(self, state: bool) -> None:
        """Set Do Not Disturb state.

        Args:
        state (boolean): true or false

        Returns json

        """
        data = {
            "deviceSerialNumber": self._device.device_serial_number,
            "deviceType": self._device._device_type,
            "enabled": state,
        }
        _LOGGER.debug(
            "%s: Setting DND state: %s data: %s",
            hide_email(self._login.email),
            state,
            json.dumps(data),
        )
        response = await self._put_request("/api/dnd/status", data=data)
        response_json, *_ = await get_json_value(response, None, dict)
        success = data == response_json
        _LOGGER.debug(
            "%s: Success: %s Response: %s",
            hide_email(self._login.email),
            success,
            response_json,
        )
        return success

    @staticmethod
    @_catch_all_exceptions
    async def get_bluetooth(login) -> dict[str, Any] | None:
        """Get paired bluetooth devices."""
        response = await AlexaAPI._static_request(
            "get", login, "/api/bluetooth", query={"cached": "false"}
        )
        response_json, *_ = await get_json_value(response, None, dict)
        return response_json

    @_catch_all_exceptions
    async def set_bluetooth(self, mac: str) -> None:
        """Pair with bluetooth device with mac address."""
        await self._post_request(
            "/api/bluetooth/pair-sink/"
            + self._device._device_type
            + "/"
            + self._device.device_serial_number,
            data={"bluetoothDeviceAddress": mac},
        )

    @_catch_all_exceptions
    async def disconnect_bluetooth(self) -> None:
        """Disconnect all bluetooth devices."""
        await self._post_request(
            "/api/bluetooth/disconnect-sink/"
            + self._device._device_type
            + "/"
            + self._device.device_serial_number,
            data=None,
        )

    @staticmethod
    @_catch_all_exceptions
    async def get_devices(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Identify all Alexa devices."""
        response = await AlexaAPI._static_request(
            "get", login, "/api/devices-v2/device", query=None
        )
        devices, *_ = await get_json_value(response, "devices", list)

        if devices is not None:
            AlexaAPI.devices[login.email] = devices
            return devices

        if login.email in AlexaAPI.devices:
            _LOGGER.debug(
                "%s: Using cached device list because device API returned no data",
                hide_email(login.email),
            )
            return AlexaAPI.devices[login.email]

        _LOGGER.warning(
            "%s: Device API returned no data and no cached device list is available",
            hide_email(login.email),
        )
        AlexaAPI.devices[login.email] = []
        return AlexaAPI.devices[login.email]

    @staticmethod
    @_catch_all_exceptions
    async def rename_device(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        device_account_id: str,
        name: str,
    ) -> bool:
        """Rename an Alexa device such as an Echo.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            serial (str): ``serialNumber`` from ``get_devices``
            device_type (str): ``deviceType`` from ``get_devices``
            device_account_id (str): ``deviceAccountId`` from ``get_devices``
            name (str): New name

        Returns:
            True if Amazon accepted the new name.

        """
        if not serial or not name:
            return False
        response = await AlexaAPI._static_request(
            "put",
            login,
            f"/api/devices-v2/device/{urllib.parse.quote(serial, safe='')}",
            data={
                "accountName": name,
                "serialNumber": serial,
                "deviceAccountId": device_account_id,
                "deviceType": device_type,
            },
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_skills(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Get the skills enabled for the account.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin

        Returns:
            The skill records of the skills store, or None if the page has no
            skill list. Each record has ``title``, ``asin``,
            ``productMetadata.skillId`` and ``productDetails.skillTypes``.

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/app/secure/your-skills-page",
            additional_headers={"Accept": SKILLS_STORE_ACCEPT},
            query={"deviceType": "app"},
            sub_domain="skills-store",
        )
        blocks, valid = await get_json_value(response, None, list)
        if not valid:
            return None
        for block in blocks:
            contents = block.get("contents") if isinstance(block, dict) else None
            if not isinstance(contents, list) or block.get("block") != "data":
                continue
            for content in contents:
                if (
                    isinstance(content, dict)
                    and content.get("id") == "skillsPageData"
                    and isinstance(content.get("contents"), dict)
                    and isinstance(content["contents"].get("products"), list)
                ):
                    return content["contents"]["products"]
        return None

    @staticmethod
    @_catch_all_exceptions
    async def get_child_mode(
        login: AlexaLogin, serial: str, device_type: str
    ) -> bool | None:
        """Return whether Amazon Kids (child mode) is active for a device.

        Amazon models the Amazon Kids/child state per device as the boolean
        ``isChildDirectedDevice``.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            serial (str): The device serial number
            device_type (str): The device type

        Returns:
            Optional[bool]: True if Amazon Kids is active, False if not,
                None if the state could not be determined.

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/device/op-mode",
            query={"deviceType": device_type, "deviceSerialNumber": serial},
        )
        value, _valid = await get_json_value(response, "isChildDirectedDevice", bool)
        return value

    @staticmethod
    @_catch_all_exceptions
    async def disable_child_mode(
        login: AlexaLogin, serial: str, device_type: str
    ) -> None:
        """Disable Amazon Kids (child mode) for a device.

        Unassigns the device from any child profile, which turns Amazon Kids
        off (``isChildDirectedDevice`` becomes False).

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): The device serial number
        device_type (str): The device type

        """
        await AlexaAPI._static_request(
            "post",
            login,
            f"/api/unassign-device-from-child/{serial}/{device_type}",
        )

    @staticmethod
    async def _parent_dashboard_subdomain(login: AlexaLogin) -> str | None:
        """Return the discovered dashboard subdomain, or None if unavailable."""
        host = await login.resolve_parent_dashboard_host()
        return host.split(".", 1)[0] if host is not None else None

    @staticmethod
    async def supports_child_profiles(login: AlexaLogin) -> bool:
        """Return whether the child-profile dashboard hostname resolves in DNS.

        This checks DNS only, not HTTP availability, account eligibility or support
        for every Amazon Kids operation. Like AlexaLogin, the marketplace is a
        bare Amazon domain; domain comparisons are case-insensitive.
        """
        return await AlexaAPI._parent_dashboard_subdomain(login) is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_child_profiles(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Return the child profiles of the Amazon household.

        Each entry contains at least ``firstName``, ``age`` and ``directedId``;
        the ``directedId`` is required to enable Amazon Kids on a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin

        Returns:
        Optional[list[dict]]: The CHILD household members, [] if the dashboard
        hostname is unavailable or there are no children, or None on error.

        """
        sub_domain = await AlexaAPI._parent_dashboard_subdomain(login)
        if sub_domain is None:
            return []

        response = await AlexaAPI._static_request(
            "get",
            login,
            "/ajax/get-household-with-age",
            sub_domain=sub_domain,
        )
        members, valid = await get_json_value(response, "members", list)
        if not valid or not members:
            return []
        return [member for member in members if member.get("role") == "CHILD"]

    @staticmethod
    @_catch_all_exceptions
    async def get_device_child(
        login: AlexaLogin, serial: str, device_type: str
    ) -> str | None:
        """Return the directedId of the child a device is assigned to.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): The device serial number
        device_type (str): The device type

        Returns:
        Optional[str]: The child directedId, or None if unassigned, unknown,
        or the dashboard hostname is unavailable.

        """
        sub_domain = await AlexaAPI._parent_dashboard_subdomain(login)
        if sub_domain is None:
            return None

        response = await AlexaAPI._static_request(
            "get",
            login,
            "/ajax/get-oobe-device-data",
            query={"deviceId": serial, "deviceTypeId": device_type},
            sub_domain=sub_domain,
        )
        value, _valid = await get_json_value(response, "childDirectedId", str)
        return value or None

    @staticmethod
    @_catch_all_exceptions
    async def enable_child_mode(
        login: AlexaLogin, serial: str, device_type: str, child_directed_id: str
    ) -> None:
        """Enable Amazon Kids by assigning a device to a child profile.

        The parent dashboard uses its own CSRF token (``ft-panda-csrf-token``),
        which is seeded by loading the device onboarding page first; the token
        is then echoed back in the ``x-amzn-csrf`` header. Unavailable
        dashboard hostnames return None without making any requests.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): The device serial number
        device_type (str): The device type
        child_directed_id (str): directedId of the child (see get_child_profiles)

        """
        sub_domain = await AlexaAPI._parent_dashboard_subdomain(login)
        if sub_domain is None:
            return None
        host = f"{sub_domain}.{login.url.lower()}"
        # Seed the parent-dashboard CSRF cookie (ft-panda-csrf-token).
        await AlexaAPI._static_request(
            "get",
            login,
            f"/oobe/brownie/start/{device_type}/{serial}",
            sub_domain=sub_domain,
        )
        additional_headers = {
            "Referer": (f"https://{host}/oobe/brownie/start/{device_type}/{serial}"),
            "Origin": f"https://{host}",
        }
        try:
            # The ft-panda-csrf-token cookie is scoped to the parent-dashboard
            # host, so it must be read for that host (not the default one).
            additional_headers["x-amzn-csrf"] = login._get_cookies_from_session(host)[
                "ft-panda-csrf-token"
            ].value
        except (KeyError, AttributeError):
            _LOGGER.debug(
                "%s: ft-panda-csrf-token not found after bootstrap; "
                "assign may be rejected",
                hide_email(login.email),
            )
        await AlexaAPI._static_request(
            "post",
            login,
            "/ajax/assign-device-to-child",
            data={
                "deviceId": serial,
                "deviceTypeId": device_type,
                "childDirectedId": child_directed_id,
            },
            additional_headers=additional_headers,
            sub_domain=sub_domain,
        )

    @staticmethod
    @_catch_all_exceptions
    async def get_wake_words(
        login: AlexaLogin, *, cached: bool = True
    ) -> list[dict[str, Any]] | None:
        """Get the wake words for the devices."""
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/wake-word",
            query={"cached": "true" if cached else "false"},
        )

        wake_words, valid = await get_json_value(response, "wakeWords", list)

        if not valid or not wake_words:
            if not cached:
                return [] if valid else None
            # Lightweight diagnostics without leaking payload contents
            try:
                body = await response.json(content_type=None)
                if isinstance(body, dict):
                    _LOGGER.debug(
                        "Wake-word API returned no usable wakeWords. "
                        "Top-level keys: %s",
                        list(body.keys()),
                    )
                else:
                    _LOGGER.debug(
                        "Wake-word API returned unexpected JSON type: %s",
                        type(body).__name__,
                    )
            except Exception as exc:
                _LOGGER.debug(
                    "Wake-word API JSON inspection failed: %s",
                    exc,
                )

            # Safe fallback: return cached value or empty list
            return AlexaAPI.wake_words.get(login.email, [])

        AlexaAPI.wake_words[login.email] = wake_words
        return wake_words

    @staticmethod
    @_catch_all_exceptions
    async def get_available_wake_words(
        login: AlexaLogin, serial: str, device_type: str, software_version: str
    ) -> list[str] | None:
        """Get wake words supported by the device and its current locale."""
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/wake-words-locale",
            query={
                "deviceSerialNumber": serial,
                "deviceType": device_type,
                "softwareVersion": software_version,
            },
        )
        words, valid = await get_json_value(response, "wakeWords", list)
        if not valid or not all(isinstance(word, str) for word in words):
            return None
        return words

    @staticmethod
    @_catch_all_exceptions
    async def set_wake_word(login: AlexaLogin, serial: str, wake_word: str) -> bool:
        """Change a device's wake word and verify that it has been applied.

        Wake words are sent in the upper case form Amazon uses, so the lower case
        value returned by ``find_wake_word()`` is accepted. Returns False if the
        device is unknown, the update is rejected, or the new wake word is not
        read back within about 80 seconds; in the last case the change may still
        be applied later.
        """
        if not isinstance(wake_word, str) or not wake_word.strip():
            return False
        wake_word = wake_word.strip().upper()
        models = await AlexaAPI.get_wake_words(login, cached=False)
        model = next(
            (
                item
                for item in models or []
                if isinstance(item, dict) and item.get("deviceSerialNumber") == serial
            ),
            None,
        )
        if model is None or not isinstance(model.get("wakeWord"), str):
            return False
        if model["wakeWord"] == wake_word:
            return True
        response = await AlexaAPI._static_request(
            "put",
            login,
            f"/api/wake-word/{serial}",
            data={**model, "wakeWord": wake_word},
        )
        if response is None or not 200 <= response.status < 300:
            return False
        # The official app re-reads uncached device state after these delays.
        for delay in (0.5, 5, 15, 30, 30):
            await asyncio.sleep(delay)
            models = await AlexaAPI.get_wake_words(login, cached=False)
            if any(
                isinstance(item, dict)
                and item.get("deviceSerialNumber") == serial
                and item.get("wakeWord") == wake_word
                for item in models or []
            ):
                return True
        return False

    @staticmethod
    @_catch_all_exceptions
    async def get_personality_styles(
        login: AlexaLogin, device_account_id: str, locale: str
    ) -> dict[str, Any] | None:
        """Return the current and available personality styles for a device.

        Returns the response containing ``curatedStyle`` and
        ``allCuratedStyles``, or None if the response is invalid.
        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/personality/v1/getstyle/"
            + urllib.parse.quote(device_account_id, safe=""),
            additional_headers={"Accept-Language": locale},
        )
        result, valid = await get_json_value(response, None, dict)
        if not valid or not isinstance(result.get("allCuratedStyles"), list):
            return None
        if not isinstance(result.get("curatedStyle"), str):
            return None
        return result

    @staticmethod
    @_catch_all_exceptions
    async def set_personality_style(
        login: AlexaLogin, device_account_id: str, style_id: str, locale: str
    ) -> bool:
        """Set an unrestricted supported style and confirm it by reading back.

        Surrounding whitespace is ignored, but style IDs are case-sensitive.
        Returns False for invalid or unsupported styles, styles requiring
        consent, rejected updates, or changes not confirmed by a fresh read.
        An unconfirmed change may still be applied later.
        """
        if not isinstance(style_id, str) or not style_id.strip():
            return False
        style_id = style_id.strip()
        current = await AlexaAPI.get_personality_styles(
            login, device_account_id, locale
        )
        if current is None:
            return False
        if not any(
            isinstance(style, dict)
            and style.get("id") == style_id
            and not style.get("restrictedAccess")
            for style in current["allCuratedStyles"]
        ):
            return False
        if current["curatedStyle"] == style_id:
            return True
        response = await AlexaAPI._static_request(
            "post",
            login,
            "/api/personality/v1/setstyle",
            data={"deviceAccountId": device_account_id, "curatedStyle": style_id},
            additional_headers={"Accept-Language": locale},
        )
        if response is None or not 200 <= response.status < 300:
            return False
        updated = await AlexaAPI.get_personality_styles(
            login, device_account_id, locale
        )
        return updated is not None and updated["curatedStyle"] == style_id

    @staticmethod
    @_catch_all_exceptions
    async def find_wake_word(login: AlexaLogin, serial: str) -> str | None:
        """Find the wake word associated to a device."""
        wake_words = (
            AlexaAPI.wake_words[login.email]
            if login.email in AlexaAPI.wake_words
            else await AlexaAPI.get_wake_words(login)
        )
        if wake_words:
            found = next(
                filter(
                    lambda wake_word: serial == wake_word["deviceSerialNumber"],
                    wake_words,
                ),
                None,
            )
            if found is not None:
                return found["wakeWord"].lower()
        return None

    @staticmethod
    @_catch_all_exceptions
    async def get_authentication(login: AlexaLogin) -> dict[str, Any] | None:
        """Get authentication json."""
        response = await AlexaAPI._static_request(
            "get",
            login,
            f"/api/users/me?platform=ios&version={LOGIN_APP_VERSION}",
            query=None,
        )
        json_resp, *_ = await get_json_value(response, None, dict)
        if json_resp:
            return {
                "authenticated": True,
                "canAccessPrimeMusicContent": json_resp.get(
                    "canAccessPrimeMusicContent", True
                ),
                "customerEmail": json_resp.get("email"),
                "customerId": json_resp.get("id"),
                "customerName": json_resp.get("fullName"),
            }
        return None

    @staticmethod
    async def _customer_history_headers(login: AlexaLogin) -> dict:
        """Build RVH headers and refresh the CSRF token when needed."""
        headers = {
            "referer": f"https://www.{login.url}",
            "anti-csrftoken-a2z": login.csrf_token,
        }
        if login.csrf_token is None or (
            int(time.time()) - login.csrf_token_created_at > 24 * 3600
        ):
            headers["anti-csrftoken-a2z"] = await login.get_csrf_token()
        return headers

    @staticmethod
    async def _request_customer_history_page(
        login, start_time, end_time, max_record_size, token, headers
    ) -> dict | None:
        """Fetch one RVH payload through the shared authenticated transport."""
        response = await AlexaAPI._static_request(
            "post",
            login,
            "/alexa-privacy/apd/rvh/customer-history-records-v2",
            data={"previousRequestToken": token},
            additional_headers=headers,
            query={
                "startTime": start_time,
                "endTime": end_time,
                "recordType": "VOICE_HISTORY",
                "maxRecordSize": max_record_size,
            },
            sub_domain="www",
        )
        payload, valid = await get_json_value(response, None, dict)
        return payload if valid else None

    @staticmethod
    def _history_next_token(token, seen) -> tuple[str | None, str]:
        """Validate tokens consistently for legacy and page callers."""
        if token is None or token == "":
            return None, "no continuation token"
        if not isinstance(token, str):
            return None, "invalid continuation token type"
        if token in seen:
            return None, "repeated continuation token"
        return token, "continue"

    @staticmethod
    @_catch_all_exceptions
    async def get_customer_history_page(  # noqa: PLR0911
        login: AlexaLogin,
        start_time: int | None = None,
        end_time: int | None = None,
        max_record_size: int | None = None,
        *,
        continuation: HistoryContinuation | None = None,
    ) -> HistoryPage:
        """Return a normalized page and an in-memory, session-scoped cursor.

        Resumption freezes the initial query. Empty pages can continue.
        Invalid/cyclic tokens are errors, never genuine exhaustion. Transport
        authentication/rate-limit exceptions and cancellation propagate.
        An error may retain the input cursor for retry. Callers must bound
        retries: the transport can hide HTTP rejection/expiry as no response.
        Connection failures raise AlexapyConnectionError, as for other requests.
        """
        session, domain, account = login.session, login.url, login.email
        if continuation is not None:
            if not isinstance(continuation, HistoryContinuation):
                return HistoryPage([], "error", error="invalid continuation")
            if (
                continuation._login is not login
                or continuation._session is not login.session
                or continuation._domain != login.url
                or continuation._account != login.email
            ):
                return HistoryPage([], "error", error="continuation scope mismatch")
            if any(
                (
                    start_time is not None and start_time != continuation.start_time,
                    end_time is not None and end_time != continuation.end_time,
                    max_record_size is not None
                    and max_record_size != continuation.max_record_size,
                )
            ):
                return HistoryPage([], "error", error="continuation query mismatch")
            start_time, end_time = continuation.start_time, continuation.end_time
            max_record_size = continuation.max_record_size
            token, seen = continuation._token, continuation._seen
        else:
            now = time.time()
            start_time = (
                int((now - 7 * 24 * 3600) * 1000) if start_time is None else start_time
            )
            end_time = int((now + 24 * 3600) * 1000) if end_time is None else end_time
            max_record_size = 1 if max_record_size is None else max_record_size
            token, seen = None, frozenset()
        headers = await AlexaAPI._customer_history_headers(login)
        if (
            login.session is not session
            or login.url != domain
            or login.email != account
        ):
            return HistoryPage(
                [], "error", error="session changed during header refresh"
            )
        payload = await AlexaAPI._request_customer_history_page(
            login, start_time, end_time, max_record_size, token, headers
        )
        if (
            login.session is not session
            or login.url != domain
            or login.email != account
        ):
            return HistoryPage([], "error", error="session changed during request")
        if payload is None:
            return HistoryPage([], "error", continuation, "invalid or missing response")
        raw = payload.get("customerHistoryRecords")
        if raw is None and "customerHistoryRecords" in payload:
            if payload.get("encodedRequestToken") not in (None, ""):
                return HistoryPage([], "error", error="null records with continuation")
            return HistoryPage([], "exhausted")
        if not isinstance(raw, list):
            return HistoryPage([], "error", error="invalid customerHistoryRecords")
        next_token, reason = AlexaAPI._history_next_token(
            payload.get("encodedRequestToken"), seen
        )
        if reason not in ("continue", "no continuation token"):
            return HistoryPage([], "error", error=reason)
        records = []
        try:
            for record in raw:
                if not isinstance(record, dict):
                    return HistoryPage([], "error", error="invalid history record")
                records.append(await AlexaAPI._normalize_history_record(login, record))
        except (TypeError, ValueError, AttributeError, KeyError):
            return HistoryPage([], "error", error="invalid history record")
        # Normalization can await wake-word lookup and yield to reauthentication.
        if (
            login.session is not session
            or login.url != domain
            or login.email != account
        ):
            return HistoryPage(
                [], "error", error="session changed during normalization"
            )
        if next_token is None:
            return HistoryPage(records, "exhausted")
        cursor = HistoryContinuation(
            start_time,
            end_time,
            max_record_size,
            login,
            session,
            domain,
            account,
            next_token,
            seen | {next_token},
        )
        return HistoryPage(records, "success", cursor)

    @staticmethod
    @_catch_all_exceptions
    async def get_customer_history_records(
        login: AlexaLogin,
        start_time: int | None = None,
        end_time: int | None = None,
        max_record_size: int | None = 1,
        *,
        max_pages: int = 1,
        stop_on_usable_activity: bool = False,
    ) -> list[dict[str, Any]] | None:
        """Get normalized customer history records, optionally across RVH pages.

        Existing callers fetch one page. ``max_record_size`` remains the page
        size; ``max_pages`` bounds the total requests (between one and ten).
        Stop early on an activity usable for last_called when requested.
        A failed page returns None, rather than presenting partial history as
        complete. Missing or repeated continuation tokens end the search.
        The default start time is seven days ago.
        """
        max_pages = max(1, min(max_pages, 10))
        start_time = (
            int((time.time() - 7 * 24 * 3600) * 1000)
            if start_time is None
            else start_time
        )
        end_time = (
            int((time.time() + 24 * 3600) * 1000) if end_time is None else end_time
        )
        extra_headers = await AlexaAPI._customer_history_headers(login)

        ret: list[dict[str, Any]] = []
        previous_token: str | None = None
        seen_tokens: set[str] = set()

        def log_stop(page_number: int, reason: str) -> None:
            _LOGGER.debug(
                "RVH pagination stopped: pages=%s, activities=%s, reason=%s",
                page_number,
                len(ret),
                reason,
            )

        for page_number in range(1, max_pages + 1):
            payload = await AlexaAPI._request_customer_history_page(
                login,
                start_time,
                end_time,
                max_record_size,
                previous_token,
                extra_headers,
            )
            if payload is None:
                log_stop(page_number, "invalid or missing response")
                return None
            customerHistoryRecords = payload.get("customerHistoryRecords")
            if customerHistoryRecords is None:
                log_stop(page_number, "null or missing customerHistoryRecords")
                return ret if "customerHistoryRecords" in payload else None
            if not isinstance(customerHistoryRecords, list):
                log_stop(page_number, "invalid customerHistoryRecords type")
                return None

            _LOGGER.debug(
                "RVH page %s/%s: records=%s, continuation_token_present=%s",
                page_number,
                max_pages,
                len(customerHistoryRecords),
                bool(payload.get("encodedRequestToken")),
            )
            for record in customerHistoryRecords:
                o = await AlexaAPI._normalize_history_record(login, record)
                ret.append(o)

                if stop_on_usable_activity and AlexaAPI._is_usable_history_activity(o):
                    log_stop(page_number, "usable activity found")
                    return ret

            token, reason = AlexaAPI._history_next_token(
                payload.get("encodedRequestToken"), seen_tokens
            )
            if reason != "continue":
                log_stop(page_number, reason)
                break
            seen_tokens.add(token)
            previous_token = token
        else:
            log_stop(max_pages, "page limit reached")

        return ret

    @staticmethod
    async def _normalize_history_record(
        login: AlexaLogin, record: dict[str, Any]
    ) -> dict[str, Any]:
        """Normalize one RVH record to the existing activity format."""
        o: dict[str, Any] = {}
        conv_parts: dict[str, list[dict[str, Any]]] = {}

        for item in record.get("voiceHistoryRecordItems") or []:
            conv_parts.setdefault(item.get("recordItemType", ""), []).append(item)

        if conv_parts:
            o["conversionDetails"] = conv_parts

        if "recordKey" in record:
            o["recordKey"] = record["recordKey"]
        if "customerId" in record:
            o["customerId"] = record["customerId"]
        record_key = (record.get("recordKey") or "").split("#")
        o["deviceType"] = (
            record_key[2] if len(record_key) > 2 and record_key[2] else None
        )
        o["creationTimestamp"] = record.get("timestamp")
        o["deviceSerialNumber"] = record_key[3] if len(record_key) > 3 else None
        o["utteranceType"] = record.get("utteranceType")
        for key in ("domain", "intent", "skillName"):
            if key in record:
                o[key] = record[key]

        wake_word = (
            await AlexaAPI.find_wake_word(login, o["deviceSerialNumber"])
            if o.get("deviceSerialNumber")
            else None
        )
        lw = wake_word.lower() if wake_word else None

        # -------- Summary (what the user said) --------
        summary_parts: list[str] = []
        for key in ("CUSTOMER_TRANSCRIPT", "ASR_REPLACEMENT_TEXT"):
            for trans in conv_parts.get(key, []):
                text = (trans.get("transcriptText") or "").strip()
                if not text:
                    continue

                text_l = text.lower()
                if lw and text_l.startswith(lw):
                    # strip original-length wake_word, then punctuation/space
                    text = text[len(wake_word) :].lstrip(" ,:").strip()
                elif text_l.startswith("alexa"):
                    text = text[5:].lstrip(" ,:").strip()

                if text:
                    summary_parts.append(text)

        o["description"] = {"summary": ", ".join(summary_parts)}

        # -------- Alexa response (what Alexa said / TTS) --------
        response_parts: list[str] = []
        for key in ("ALEXA_RESPONSE", "TTS_REPLACEMENT_TEXT"):
            for trans in conv_parts.get(key, []):
                text = (trans.get("transcriptText") or "").strip()
                if text:
                    response_parts.append(text)

        o["alexaResponse"] = ", ".join(response_parts)

        # -------- Persons (Alexa voice ID) and utterance id --------
        o["personsInfo"] = AlexaAPI._merge_history_persons(
            [
                record.get("personsInfo"),
                *AlexaAPI._history_item_persons(record.get("voiceHistoryRecordItems")),
            ]
        )
        for item in record.get("voiceHistoryRecordItems") or []:
            utterance_id = item.get("utteranceId") if isinstance(item, dict) else None
            if isinstance(utterance_id, str) and utterance_id:
                o["utteranceId"] = utterance_id
                break

        return o

    @staticmethod
    def _history_item_persons(items: Any) -> list[Any]:
        """Return the person lists of history items in merge order.

        Transcript items come first, then the other items, then the profile
        item.
        """
        if not isinstance(items, list):
            return []
        items = [item for item in items if isinstance(item, dict)]

        def rank(item: dict[str, Any]) -> int:
            kind = item.get("recordItemType")
            if kind == "CUSTOMER_TRANSCRIPT":
                return 0
            return 2 if kind == "PROFILE" else 1

        return [item.get("personsInfo") for item in sorted(items, key=rank)]

    @staticmethod
    def _merge_history_persons(sources: list[Any]) -> list[dict[str, Any]]:
        """Merge person lists into one list of distinct persons.

        Persons are deduplicated by ``personId``; entries without an id are
        deduplicated by first name. Malformed entries are skipped.
        """
        persons: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for source in sources:
            if not isinstance(source, list):
                continue
            for info in source:
                if not isinstance(info, dict):
                    continue
                person = {
                    key: value if isinstance(value, str) and value else None
                    for key, value in (
                        ("personId", info.get("personId")),
                        ("personFirstName", info.get("personFirstName")),
                        ("personType", info.get("personType")),
                    )
                }
                if person["personId"]:
                    key = ("id", person["personId"])
                elif person["personFirstName"]:
                    key = ("name", person["personFirstName"])
                else:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                persons.append(person)
        return persons

    @staticmethod
    def history_record_persons(record: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the persons Alexa voice ID attached to a history record.

        Each person is a dict with ``personId``, ``personFirstName`` and
        ``personType`` as Amazon sends them (``None`` when absent). The list is
        empty when nobody was recognised; an empty list does not mean the
        account owner spoke.

        Uses the record's ``personsInfo`` when present and otherwise rebuilds
        it from ``conversionDetails``, so records normalized by an older
        AlexaPy work too.
        """
        if not isinstance(record, dict):
            return []
        persons = record.get("personsInfo")
        if isinstance(persons, list):
            return AlexaAPI._merge_history_persons([persons])
        details = record.get("conversionDetails")
        if not isinstance(details, dict):
            return []
        items = [
            item
            for group in details.values()
            if isinstance(group, list)
            for item in group
        ]
        return AlexaAPI._merge_history_persons(AlexaAPI._history_item_persons(items))

    @staticmethod
    @_catch_all_exceptions
    async def get_activities(
        login: AlexaLogin, items: int = 10
    ) -> dict[str, Any] | None:
        """Get activities json."""
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/activities",
            query={"startTime": "", "size": items, "offset": 1},
        )
        result, *_ = await get_json_value(response, "activities", dict)
        return result

    @staticmethod
    @_catch_all_exceptions
    async def get_device_preferences(login: AlexaLogin) -> dict[str, Any] | None:
        """Identify all Alexa device preferences."""
        response = await AlexaAPI._static_request(
            "get", login, "/api/device-preferences", query={}
        )
        response_json, *_ = await get_json_value(response, None, dict)
        return response_json

    @staticmethod
    async def get_device_setting(
        login: AlexaLogin, device_account_id: str, setting: str
    ) -> tuple[int, Any]:
        """Return (HTTP status, decoded value) for one device setting.

        A 400 status means Amazon does not support the setting on the device.
        Other non-200 statuses are temporary and can be retried. A 401 that
        persists after the retry raises AlexapyLoginError and marks the login
        as failed, as for every other request. The response is released before
        returning.
        """
        if not device_account_id:
            return 0, None
        result = await AlexaAPI._static_request(
            "get",
            login,
            f"/api/v1/devices/{urllib.parse.quote(device_account_id, safe='')}"
            f"/settings/{urllib.parse.quote(setting, safe='')}",
            with_status=True,
        )
        if result is None:  # pragma: no cover - defensive
            return 0, None
        status, response = result
        try:
            if status != 200:
                return status, None
            try:
                data = await response.json(content_type=None)
            except (TypeError, ValueError):
                return status, None
            value = data.get("value") if isinstance(data, dict) else None
            if isinstance(value, str):
                with contextlib.suppress(TypeError, ValueError):
                    value = json.loads(value)
            if value is None or isinstance(value, (dict, list)):
                return status, None
            return status, value
        finally:
            response.release()

    @staticmethod
    async def set_device_setting(
        login: AlexaLogin, device_account_id: str, setting: str, value: Any
    ) -> bool:
        """Write one device setting and return whether Amazon accepted it."""
        if not device_account_id:
            return False
        response = await AlexaAPI._static_request(
            "put",
            login,
            f"/api/v1/devices/{urllib.parse.quote(device_account_id, safe='')}"
            f"/settings/{urllib.parse.quote(setting, safe='')}",
            data={"value": json.dumps(value)},
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_automations(
        login: AlexaLogin, items: int = 1000
    ) -> list[dict[str, Any]] | None:
        """Identify all Alexa automations."""
        response = await AlexaAPI._static_request(
            "get", login, "/api/behaviors/v2/automations", query={"limit": items}
        )
        response_json, *_ = await get_json_value(response, None, list)
        return response_json

    @staticmethod
    def _is_usable_history_activity(activity: dict[str, Any]) -> bool:
        """Identify voice history suitable for last_called."""
        serial = activity.get("deviceSerialNumber")
        summary = (activity.get("description") or {}).get("summary")
        return (
            isinstance(serial, str)
            and bool(serial.strip())
            and activity.get("utteranceType")
            not in ("DEVICE_ARBITRATION", "ASR_TIMEOUT", "WAKE_WORD_ONLY")
            and isinstance(summary, str)
            and any(char.isalnum() for char in summary)
        )

    @staticmethod
    @_catch_all_exceptions
    async def get_last_device_serial(
        login: AlexaLogin, items: int = 10
    ) -> dict[str, Any] | None:
        """Identify the last device's serial number and last summary.

        Search up to ten RVH pages of ``items`` records for the latest
        usable voice command with a device serial number. The existing
        default history time window applies to every page.
        """
        try:
            response = await AlexaAPI.get_customer_history_records(
                login,
                max_record_size=items,
                max_pages=10,
                stop_on_usable_activity=True,
            )
        except TypeError as e:
            _LOGGER.debug("Customer history request failed: %s", e)
            return None
        if response is not None:
            for last_activity in response:
                summary = ""
                if AlexaAPI._is_usable_history_activity(last_activity):
                    with contextlib.suppress(AttributeError, JSONDecodeError):
                        summary = last_activity["description"]["summary"]
                    persons = AlexaAPI.history_record_persons(last_activity)
                    _LOGGER.debug(
                        "Last called record persons: %s",
                        [hide_person(person) for person in persons],
                    )
                    return {
                        "serialNumber": (last_activity["deviceSerialNumber"]),
                        "timestamp": last_activity["creationTimestamp"],
                        "summary": summary,
                        "response": last_activity.get("alexaResponse", ""),
                        "personsInfo": persons,
                    }

        return None

    @_catch_all_exceptions
    async def set_guard_state(
        self, entity_id: str, state: str, queue_delay: float = 1.5
    ) -> None:
        """Set Guard state.

        Args:
            entity_id (str): numeric ending of applianceId of RedRock Panel
            state (str): AWAY, HOME
            queue_delay (float, optional): The number of seconds to wait
                                            for commands to queue together.
                                            Defaults to 1.5.
                                            Must be positive.

        """
        _LOGGER.debug(
            "%s: Setting Guard state: %s ", hide_email(self._login.email), state
        )

        await self.send_sequence(
            "controlGuardState",
            target=entity_id,
            operationId="controlGuardState",
            state=state,
            skillId="amzn1.ask.skill.f71a9b50-e99a-4669-a226-d50ebb5e0830",
            queue_delay=queue_delay,
        )

    @staticmethod
    @_catch_all_exceptions
    async def get_guard_state(
        login: AlexaLogin, entity_id: str
    ) -> dict[str, Any] | None:
        """Get state of Alexa guard.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        entity_id (str): applianceId of RedRock Panel

        Returns json

        """
        return await AlexaAPI.get_entity_state(login, appliance_ids=[entity_id])

    @staticmethod
    @_catch_all_exceptions
    async def get_entity_state(
        login: AlexaLogin,
        entity_ids: list[str] | None = None,
        appliance_ids: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Get the current state of multiple appliances.

        Note that this can take both entity_ids and appliance_ids.
        If you have both pieces of data available, prefer the entity id. A single entity might have multiple
        appliance ids. Its easier to ensure you don't miss data by just providing entity id instead.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        entity_ids (List[str]): The list of entities you want information about.
        appliance_ids: (List[str]): The list of appliances you want information about.

        Returns json

        """  # noqa: E501
        state_requests = []
        if entity_ids is not None:
            for entity_id in entity_ids:
                state_requests.append({"entityId": entity_id, "entityType": "ENTITY"})
        if appliance_ids is not None:
            for appliance_id in appliance_ids:
                state_requests.append(
                    {"entityId": appliance_id, "entityType": "APPLIANCE"}
                )
        data = {"stateRequests": state_requests}
        response = await AlexaAPI._static_request(
            "post", login, "/api/phoenix/state", data=data
        )
        response_json, *_ = await get_json_value(response, None, dict)
        _LOGGER.debug(
            "%s: get_entity_state response: %s", hide_email(login.email), response_json
        )
        return response_json

    @staticmethod
    @_catch_all_exceptions
    async def get_entity_state_gql(
        login: AlexaLogin,
        entity_ids: list[str],
        *,
        endpoints: list[dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]] | None:
        """Read normalized capability states using the account's discovery snapshot.

        Pass endpoint rows from this login's get_devices_gql (including their
        top-level IDs). Results are keyed by legacy entity ID. Unmapped entities
        and unsupported properties are omitted. None means requests were made
        but no batch succeeded. Usable data survives partial GraphQL errors.
        This read does not perform discovery or call Phoenix.
        """
        requested = set(entity_ids)
        by_endpoint = endpoint_entity_ids(endpoints, requested)
        if not by_endpoint:
            return {}

        result: dict[str, list[dict[str, Any]]] = {}
        received_batch = False
        endpoint_ids = list(by_endpoint)
        batch_size = _ENDPOINT_STATE_BATCH_SIZE
        try:
            # Keep retries inside the same budget as response reading and batching.
            async with asyncio.timeout(_ENDPOINT_STATE_TIMEOUT):
                for start in range(0, len(endpoint_ids), batch_size):
                    batch = endpoint_ids[start : start + batch_size]
                    response = await AlexaAPI._static_request(
                        "post",
                        login,
                        "/nexus/v1/graphql",
                        data={
                            "operationName": "getEndpointFeatures",
                            "query": ENDPOINT_FEATURES_QUERY,
                            "variables": {"endpointIds": batch},
                        },
                    )
                    if response is None or isinstance(response, tuple):
                        break
                    body, valid = await get_json_value(response, None, dict)
                    if not valid:
                        break
                    data = body.get("data")
                    listing = (
                        data.get("listEndpoints") if isinstance(data, dict) else None
                    )
                    rows = (
                        listing.get("endpoints") if isinstance(listing, dict) else None
                    )
                    errors = body.get("errors")
                    if errors:
                        _LOGGER.debug("getEndpointFeatures returned GraphQL errors")
                    if not isinstance(rows, list):
                        break
                    received_batch = True
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        endpoint_id = row.get("endpointId")
                        if not isinstance(endpoint_id, str) or endpoint_id not in batch:
                            continue
                        states = feature_states(row.get("features"))
                        if states:
                            for entity_id in by_endpoint[endpoint_id]:
                                result.setdefault(entity_id, []).extend(states)
                    if isinstance(errors, list) and await AlexaAPI._is_gql_throttled(
                        response
                    ):
                        break
        except TimeoutError:
            _LOGGER.debug("getEndpointFeatures exceeded its request budget")
        return result if received_batch else None

    @staticmethod
    @_catch_all_exceptions
    async def static_set_guard_state(
        login: AlexaLogin, entity_id: str, state: str
    ) -> dict[str, Any] | None:
        """Set state of Alexa guard.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        entity_id (str): entityId of RedRock Panel
        state (str): ARMED_AWAY, ARMED_STAY

        Returns json

        """
        parameters = {"action": "controlSecurityPanel", "armState": state}
        data = {
            "controlRequests": [
                {
                    "entityId": entity_id,
                    "entityType": "APPLIANCE",
                    "parameters": parameters,
                }
            ]
        }
        response = await AlexaAPI._static_request(
            "put", login, "/api/phoenix/state", data=data
        )
        response_json, *_ = await get_json_value(response, None, dict)
        _LOGGER.debug(
            "%s: set_guard_state response: %s for data: %s ",
            hide_email(login.email),
            response_json,
            json.dumps(data),
        )
        return response_json

    @staticmethod
    @_catch_all_exceptions
    async def set_light_state(
        login: AlexaLogin,
        entity_id: str,
        power_on: bool = True,
        brightness: int | None = None,
        color_name: str | None = None,
        color_temperature_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Set state of a light.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        entity_id (str): Entity ID of The light. Not the Application ID.
        power_on (bool): Should the light be on or off.
        brightness (Optional[int]): 0-100 or None to leave as is
        color_name (Optional[str]): The name of a color that Alexa supports in snake case.
        color_temperature_name (Optional[str]): The name of a color temperature name that Alexa supports in snake case.

        Returns json

        """  # noqa: E501
        control_requests = [
            {
                "entityId": entity_id,
                "entityType": "ENTITY",
                "parameters": {"action": "turnOn" if power_on else "turnOff"},
            }
        ]

        if brightness is not None and 0 <= brightness <= 100:
            control_requests.append(
                {
                    "entityId": entity_id,
                    "entityType": "ENTITY",
                    "parameters": {
                        "action": "setBrightness",
                        "brightness": str(brightness),
                    },
                }
            )

        if color_name is not None:
            control_requests.append(
                {
                    "entityId": entity_id,
                    "entityType": "ENTITY",
                    "parameters": {"action": "setColor", "colorName": color_name},
                }
            )

        if color_temperature_name is not None:
            control_requests.append(
                {
                    "entityId": entity_id,
                    "entityType": "ENTITY",
                    "parameters": {
                        "action": "setColorTemperature",
                        "colorTemperatureName": color_temperature_name,
                    },
                }
            )

        data = {"controlRequests": control_requests}

        response = await AlexaAPI._static_request(
            "put", login, "/api/phoenix/state", data=data
        )
        response_json, *_ = await get_json_value(response, None, dict)
        _LOGGER.debug(
            "%s: set_light_state response: %s for data: %s ",
            hide_email(login.email),
            response_json,
            json.dumps(data),
        )
        return response_json

    @staticmethod
    async def _graphql_request(
        login: AlexaLogin,
        query: str,
        *,
        variables: dict[str, Any] | None = None,
    ) -> ClientResponse | None:
        """Send GraphQL through the existing Alexa website API request path.

        Queries and mutations share transport and payload construction. Callers
        handle the GraphQL response's `data` and `errors` according to their
        own validation and fallback rules.
        """
        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables
        return await AlexaAPI._static_request(
            "post", login, "/nexus/v1/graphql", data=payload
        )

    @staticmethod
    @_catch_all_exceptions
    async def get_calendar_events(
        login: AlexaLogin, start: datetime.datetime, end: datetime.datetime
    ) -> list[dict[str, Any]] | None:
        """Fetch all calendar events for the signed-in account and date range."""
        if (
            not isinstance(start, datetime.datetime)
            or not isinstance(end, datetime.datetime)
            or start.utcoffset() is None
            or end.utcoffset() is None
            or end <= start
        ):
            raise ValueError(
                "Calendar dates must be increasing, timezone-aware datetimes"
            )

        response = await AlexaAPI._static_request(
            "post",
            login,
            "/api/profile/graphql",
            data={
                "query": (
                    "query ElementsRemindersAlarmsTimers_listProfiles "
                    "{ account { customerId } }"
                ),
                "operationName": "ElementsRemindersAlarmsTimers_listProfiles",
            },
            use_discovered_api_base=True,
        )
        person_id, valid = await get_json_value(
            response, "data.account.customerId", str
        )
        if not valid or not person_id:
            return None

        query = {
            "startDateTime": str(int(start.timestamp() * 1000)),
            "endDateTime": str(int(end.timestamp() * 1000)),
            "pageSize": "250",
            "pagingBackward": "false",
            "includeMetadata": "true",
        }
        events: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(20):
            response = await AlexaAPI._static_request(
                "get",
                login,
                "/api/calendar/events/getEvents/"
                + urllib.parse.quote(person_id, safe=""),
                query=query,
                use_discovered_api_base=True,
            )
            body, valid = await get_json_value(response, None, dict)
            if not valid or not isinstance(body.get("events"), list):
                return None
            if any(not isinstance(event, dict) for event in body["events"]):
                return None
            events.extend(body["events"])
            token = body.get("paginationToken")
            if token is None or token == "":
                return events
            if not isinstance(token, str) or token in seen:
                return None
            seen.add(token)
            query["paginationToken"] = token
        return None

    @staticmethod
    async def get_calendar_event(
        login: AlexaLogin, event: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Fetch details for an event returned by get_calendar_events."""
        if not isinstance(event, dict) or any(
            not isinstance(event.get(key), str) or not event[key]
            for key in ("id", "calendarId", "calendarAccountId")
        ):
            raise ValueError(
                "Calendar event must have id, calendarId and calendarAccountId"
            )
        # Pass only an opaque key on, so a logged error cannot hold event details.
        key = _CalendarEventKey(
            event["id"], event["calendarId"], event["calendarAccountId"]
        )
        return await AlexaAPI._get_calendar_event(login, key)

    @staticmethod
    @_catch_all_exceptions
    async def _get_calendar_event(
        login: AlexaLogin, key: "_CalendarEventKey"
    ) -> dict[str, Any] | None:
        """Send the detail request for one calendar event."""
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/calendar/events/getEvent/"
            + urllib.parse.quote(key.event_id, safe=""),
            query={
                "calendarId": key.calendar_id,
                "generatedAccountId": key.account_id,
                "includeMetadata": "true",
            },
            use_discovered_api_base=True,
        )
        result, valid = await get_json_value(response, "event", dict)
        return result if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def get_calendar_accounts(login: AlexaLogin) -> dict[str, Any] | None:
        """Return the current account's linked calendar providers and metadata."""
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/calendar/accounts",
            query={
                "customerId": login.customer_id,
                "personalized": "true",
                "thirdPartyRefreshRequired": "false",
                "writePreferencesRequired": "true",
            },
            use_discovered_api_base=True,
        )
        body, valid = await get_json_value(response, None, dict)
        return body if valid and isinstance(body.get("accountList"), list) else None

    @staticmethod
    @_catch_all_exceptions
    async def get_calendar_schedule(
        login: AlexaLogin,
        start: datetime.datetime | None = None,
        end: datetime.datetime | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the complete schedule and first-page account metadata.

        Without a range, poll the next minute as the Alexa app does. A schedule
        includes reminders as well as calendar events. Subsequent page metadata
        is not merged because Amazon may return different per-page preferences.
        """
        if start is None and end is None:
            start = datetime.datetime.now(datetime.UTC)
            end = start + datetime.timedelta(minutes=1)
        if (
            not isinstance(start, datetime.datetime)
            or not isinstance(end, datetime.datetime)
            or start.utcoffset() is None
            or end.utcoffset() is None
            or end <= start
        ):
            raise ValueError(
                "Calendar dates must be increasing, timezone-aware datetimes"
            )

        query = {
            "startDateTime": start.astimezone(datetime.UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "endDateTime": end.astimezone(datetime.UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "maxTimeOffsetFromRealTimeData": "1800",
            "pagingBackward": "false",
            "pageSize": "250",
            "includeAccountMetadata": "true",
        }
        first: dict[str, Any] | None = None
        items: list[Any] = []
        seen: set[str] = set()
        for _ in range(20):
            response = await AlexaAPI._static_request(
                "get",
                login,
                "/api/calendar/events/getSchedule",
                query=query,
                use_discovered_api_base=True,
            )
            page, valid = await get_json_value(response, None, dict)
            if not valid or not isinstance(page.get("scheduleItemList"), list):
                return None
            if first is None:
                first = page.copy()
            items.extend(page["scheduleItemList"])
            token = page.get("paginationToken")
            if token is None or token == "":
                first["scheduleItemList"] = items
                first["paginationToken"] = None
                return first
            if not isinstance(token, str) or token in seen:
                return None
            seen.add(token)
            query["paginationToken"] = token
        return None

    @staticmethod
    @_catch_all_exceptions
    async def set_light_state_gql(
        login: AlexaLogin,
        entity_id: str,
        power_on: bool = True,
        *,
        endpoints: list[dict[str, Any]],
        brightness: int | None = None,
        color: tuple[float, float, float] | None = None,
        color_temperature: int | None = None,
    ) -> bool:
        """Write light or plug state using this login's endpoint discovery rows.

        Color is hue in degrees, saturation and brightness in [0, 1].
        Return True only if Amazon acknowledges every operation. False can
        include partial application. Call get_entity_state_gql to reconcile.
        """
        mapping = endpoint_entity_ids(endpoints, {entity_id})
        if len(mapping) != 1 or (brightness is not None and not 0 <= brightness <= 100):
            return False
        if color is not None and (
            color_temperature is not None
            or len(color) != 3
            or not 0 <= color[0] <= 360
            or not all(0 <= value <= 1 for value in color[1:])
        ):
            return False
        if color_temperature is not None and color_temperature <= 0:
            return False

        endpoint_id = next(iter(mapping))
        requests = [
            {
                "endpointId": endpoint_id,
                "featureName": "power",
                "featureOperationName": "turnOn" if power_on else "turnOff",
            }
        ]
        for feature, operation, key, value in (
            ("brightness", "setBrightness", "brightness", brightness),
            (
                "color",
                "setColor",
                "color",
                dict(zip(("hue", "saturation", "brightness"), color, strict=True))
                if color is not None
                else None,
            ),
            (
                "colorTemperature",
                "setColorTemperature",
                "colorTemperatureInKelvin",
                color_temperature,
            ),
        ):
            if value is not None:
                requests.append(
                    {
                        "endpointId": endpoint_id,
                        "featureName": feature,
                        "featureOperationName": operation,
                        "payload": {key: value},
                    }
                )

        try:
            async with asyncio.timeout(_ENDPOINT_STATE_TIMEOUT):
                response = await AlexaAPI._static_request(
                    "post",
                    login,
                    "/nexus/v1/graphql",
                    data={
                        "operationName": "setEndpointFeatures",
                        "query": SET_ENDPOINT_FEATURES_MUTATION,
                        "variables": {
                            "setEndpointFeaturesInput": {
                                "featureControlRequests": requests,
                            }
                        },
                    },
                )
                if (
                    response is None
                    or isinstance(response, tuple)
                    or not (200 <= response.status < 300)
                ):
                    return False
                body, valid = await get_json_value(response, None, dict)
        except TimeoutError:
            return False

        return valid and mutation_acknowledged(body, requests)

    @staticmethod
    @_catch_all_exceptions
    async def get_devices_gql(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Get devices of the Alexa network.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin

        Returns:
            Endpoint dictionaries containing id, friendlyName, model,
            dmsIdentifier and legacyAppliance, or None when the response has no
            endpoint list. The id is the endpoint ID that the smart-home mutations
            such as set_endpoint_friendly_name take. friendlyName is the name the
            Alexa app shows; legacyAppliance.friendlyName can differ from it, for
            example after the device was renamed in the app. Model and identifier
            metadata may be null. Only PLAIN model values are readable descriptions;
            a model description does not necessarily include a hardware generation.
            Match dmsIdentifier.deviceType and dsn to the REST deviceType and
            serialNumber rather than matching by a customer-assigned device name.
            If Amazon rejects the expanded query, the original legacy-only query is
            used instead and the id, friendlyName, model and dmsIdentifier keys
            are absent.

        """
        email = login.email
        expanded = email not in AlexaAPI._gql_legacy_accounts
        response = await AlexaAPI._graphql_request(
            login, GQL_SMARTHOME_QUERY if expanded else GQL_SMARTHOME_QUERY_LEGACY
        )
        result, *_ = await get_json_value(response, "data.endpoints.items", list)
        if result is not None or not expanded:
            return result
        if await AlexaAPI._is_gql_throttled(response):
            return None
        # Amazon may reject the added metadata fields for some accounts or
        # marketplaces; keep device discovery working with the original query.
        _LOGGER.debug(
            "%s: Expanded smart-home query failed; retrying with the legacy query",
            hide_email(email),
        )
        response = await AlexaAPI._graphql_request(login, GQL_SMARTHOME_QUERY_LEGACY)
        result, *_ = await get_json_value(response, "data.endpoints.items", list)
        if result is not None:
            AlexaAPI._gql_legacy_accounts.add(email)
        return result

    @staticmethod
    async def _is_gql_throttled(response: ClientResponse | None) -> bool:
        """Return True if a GraphQL response reports throttling."""
        if response is None:
            return False
        try:
            body = await response.json(content_type=None)
        except Exception:
            return False
        errors = body.get("errors") if isinstance(body, dict) else None
        return any(
            isinstance(error, dict)
            and isinstance(error.get("extensions"), dict)
            and error["extensions"].get("errorCode") == "TOO_MANY_REQUESTS"
            for error in errors or []
        )

    @staticmethod
    @_catch_all_exceptions
    async def get_network_details(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Get the network of devices that Alexa is aware of.

        Args:
            login: (AlexaLogin): Successfully logged in AlexaLogin

        Returns:
            List of legacy appliance dicts, or None if no legacy appliances
            are present or the response is missing.
        """
        network_detail = await AlexaAPI.get_devices_gql(login)
        email = hide_email(login.email)
        if network_detail is None:
            _LOGGER.warning("%s: get_devices_gql returned None", email)
            return None

        details: list[dict[str, Any]] = []
        for el in network_detail:
            legacy = el.get("legacyAppliance")
            if isinstance(legacy, dict):
                details.append(legacy)
            else:
                _LOGGER.debug("%s: get_devices_gql skipped element: %s", email, el)

        _LOGGER.debug("%s: get_devices_gql raw response: %s", email, network_detail)
        return details or None

    @staticmethod
    @_catch_all_exceptions
    async def get_device_groups_gql(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Return the smart-home groups using the official GraphQL API.

        Group ``id`` and ``memberDevices.items[].id`` are GraphQL identifiers,
        not Phoenix ``groupId`` or ``applianceId`` values. The returned list is
        not a drop-in replacement for ``get_appliance_groups``.

        Member lists are requested without pagination information, so it is not
        verified that ``memberDevices`` is complete for a large group. Check it
        before writing it back with ``set_device_group_members_gql``, which
        removes every device that is not in the new list.
        """
        response = await AlexaAPI._static_request(
            "post", login, "/nexus/v1/graphql", data={"query": GQL_DEVICE_GROUPS}
        )
        body, valid = await get_json_value(response, None, dict)
        if not valid or body.get("errors"):
            return None
        data = body.get("data")
        result = data.get("listDeviceGroups") if isinstance(data, dict) else None
        if not isinstance(result, dict) or result.get("completeResult") is not True:
            return None
        pagination = result.get("paginationInfo")
        if not isinstance(pagination, dict) or pagination.get("nextToken"):
            return None
        groups = result.get("deviceGroups")
        if not isinstance(groups, list) or not all(
            isinstance(group, dict) and isinstance(group.get("id"), str)
            for group in groups
        ):
            return None
        total_count = pagination.get("totalCount")
        return (
            groups if type(total_count) is int and total_count == len(groups) else None
        )

    @staticmethod
    def _are_endpoint_ids(value: object) -> bool:
        """Return True for a list that holds only smart-home endpoint IDs.

        Other iterables are refused: checking a generator would consume it, and
        an empty string would pass, both replacing the members with nothing.
        """
        return isinstance(value, list) and all(
            isinstance(item, str) and item.startswith("amzn1.alexa.endpoint.")
            for item in value
        )

    @staticmethod
    async def _device_group_mutation(
        login: AlexaLogin, query: str, variables: dict[str, Any], field: str
    ) -> dict[str, Any] | None:
        """Send a GraphQL group mutation once; never retry an ambiguous write."""
        await login._refresh_session_if_expired()
        if login.close_requested or (
            login.status and not login.status.get("login_successful")
        ):
            return None
        session = login.session
        if session is None or session.closed:
            return None
        response = await send_request(
            session,
            "post",
            URL(f"https://alexa.{login.url}/nexus/v1/graphql"),
            login,
            RequestProfile.WEB_API,
            data={"query": query, "variables": variables},
            allow_redirects=False,
        )
        checked = await AlexaAPI._process_response(response, login)
        if checked is None or checked.status != 200:
            return None
        body, valid = await get_json_value(checked, None, dict)
        if not valid or body.get("errors"):
            _LOGGER.debug("%s: GraphQL group %s failed", hide_email(login.email), field)
            return None
        data = body.get("data")
        result = data.get(field) if isinstance(data, dict) else None
        return result if isinstance(result, dict) else None

    @staticmethod
    @_catch_all_exceptions
    async def create_device_group_gql(
        login: AlexaLogin,
        name: str,
        endpoint_ids: list[str] | None = None,
        *,
        home_ids: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Create a smart-home group; return the native GraphQL group document.

        Members must be ``id`` values from ``get_devices_gql``, not Phoenix
        appliance IDs. Pass ``home_ids`` to select homes in multi-premises
        accounts. Omit ``endpoint_ids`` to send the app's name-only payload.
        """
        if not name.strip() or (
            endpoint_ids is not None and not AlexaAPI._are_endpoint_ids(endpoint_ids)
        ):
            return None
        variables: dict[str, Any] = {"friendlyName": name}
        if endpoint_ids is not None:
            variables["memberDeviceIds"] = list(dict.fromkeys(endpoint_ids))
        if home_ids is not None:
            variables["homeIds"] = list(dict.fromkeys(home_ids))
        result = await AlexaAPI._device_group_mutation(
            login, GQL_CREATE_DEVICE_GROUP, variables, "createDeviceGroup"
        )
        group = result.get("deviceGroup") if isinstance(result, dict) else None
        return (
            group
            if isinstance(group, dict)
            and isinstance(group.get("id"), str)
            and group["id"].startswith(ALEXA_ENDPOINT_GROUP_ACI_PREFIX)
            else None
        )

    @staticmethod
    @_catch_all_exceptions
    async def rename_device_group_gql(
        login: AlexaLogin, group_id: str, name: str
    ) -> bool:
        """Rename a GraphQL smart-home group without changing its membership."""
        if not group_id.startswith(ALEXA_ENDPOINT_GROUP_ACI_PREFIX) or not name.strip():
            return False
        result = await AlexaAPI._device_group_mutation(
            login,
            GQL_RENAME_DEVICE_GROUP,
            {"deviceGroupId": group_id, "friendlyName": name},
            "updateDeviceGroup",
        )
        group = result.get("deviceGroup") if isinstance(result, dict) else None
        if not isinstance(group, dict) or group.get("id") != group_id:
            return False
        friendly_name = group.get("friendlyName")
        value = friendly_name.get("value") if isinstance(friendly_name, dict) else None
        return isinstance(value, dict) and value.get("text") == name

    @staticmethod
    @_catch_all_exceptions
    async def set_device_group_members_gql(
        login: AlexaLogin, group_id: str, endpoint_ids: list[str]
    ) -> bool:
        """Replace group members; return True if GraphQL accepts the update.

        ``endpoint_ids`` must be a list of endpoint IDs; an empty list removes
        every member. Any other value returns False without a request.

        The mutation response may contain a paginated member list, so it is
        not used to verify the entire resulting membership.
        """
        if not group_id.startswith(
            ALEXA_ENDPOINT_GROUP_ACI_PREFIX
        ) or not AlexaAPI._are_endpoint_ids(endpoint_ids):
            return False
        members = list(dict.fromkeys(endpoint_ids))
        result = await AlexaAPI._device_group_mutation(
            login,
            GQL_REPLACE_DEVICE_GROUP_MEMBERS,
            {"deviceGroupId": group_id, "memberDeviceIds": members},
            "updateDeviceGroup",
        )
        group = result.get("deviceGroup") if isinstance(result, dict) else None
        return isinstance(group, dict) and group.get("id") == group_id

    @staticmethod
    @_catch_all_exceptions
    async def delete_device_group_gql(login: AlexaLogin, group_id: str) -> bool:
        """Delete a GraphQL smart-home group, leaving its devices intact."""
        if not group_id.startswith(ALEXA_ENDPOINT_GROUP_ACI_PREFIX):
            return False
        result = await AlexaAPI._device_group_mutation(
            login,
            GQL_DELETE_DEVICE_GROUP,
            {"deviceGroupId": group_id},
            "deleteDeviceGroup",
        )
        return isinstance(result, dict) and result.get("deviceGroupId") == group_id

    @staticmethod
    @_catch_all_exceptions
    async def get_appliance_groups(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Get the smart-home groups (rooms) of the account.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin

        Returns:
            The group documents as Amazon returns them, or None if the response
            has no group list. Each document has at least ``groupId``, ``name``
            and ``applianceIds``; the members are the ``applianceId`` values of
            ``get_network_details``.

        """
        response = await AlexaAPI._static_request("get", login, "/api/phoenix/group")
        result, *_ = await get_json_value(response, "applianceGroups", list)
        return result

    @staticmethod
    def _appliance_group_uri(group_id: str) -> str:
        """Return the URI of one smart-home group."""
        return f"/api/phoenix/group/{urllib.parse.quote(group_id, safe='')}"

    @staticmethod
    def _appliance_group_lock(login: AlexaLogin) -> asyncio.Lock:
        """Return the lock that serializes the group changes of one account.

        Creating a group reads the groups before and after the request, and
        renaming a group or changing its members reads the group and writes
        the whole document back. Overlapping changes of one account could
        otherwise return the wrong new group or undo each other. The lock is
        kept per account email, so it also holds across a new login object.
        """
        return AlexaAPI._appliance_group_locks.setdefault(login.email, asyncio.Lock())

    @staticmethod
    @_catch_all_exceptions
    async def create_appliance_group(
        login: AlexaLogin, name: str, appliance_ids: list[str] | None = None
    ) -> dict[str, Any] | None:
        """Create a smart-home group (room).

        Amazon answers without a body, so the groups are read before and after
        the request. The new group is the one with the given name that was not
        there before. Group changes of one account through this class run one
        after the other, so another change cannot slip in between. A group with
        the same name that appears in the meantime from elsewhere, such as the
        Alexa app, makes the result ambiguous; then None is returned rather
        than a guess.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            name (str): Name of the new group
            appliance_ids (list[str] | None): Members, as ``applianceId``
                values. Duplicates are dropped, the order is kept.

        Returns:
            The document of the new group, or None if the name is empty, the
            groups cannot be read, the request failed, the new group is not in
            the list afterwards or more than one new group has the name.

        """
        if not name:
            return None
        async with AlexaAPI._appliance_group_lock(login):
            before = await AlexaAPI.get_appliance_groups(login)
            if before is None:
                return None
            known = {group.get("groupId") for group in before}
            response = await AlexaAPI._static_request(
                "post",
                login,
                "/api/phoenix/group",
                data={
                    "name": name,
                    "type": "SPACE",
                    "applianceIds": list(dict.fromkeys(appliance_ids or [])),
                    "defaults": [],
                    "childIds": [],
                },
            )
            if response is None:
                return None
            after = await AlexaAPI.get_appliance_groups(login)
        created = [
            group
            for group in after or []
            if group.get("name") == name and group.get("groupId") not in known
        ]
        if len(created) > 1:
            _LOGGER.warning(
                "%s: %s new smart-home groups have the requested name; "
                "not guessing which one was created",
                hide_email(login.email),
                len(created),
            )
            return None
        return created[0] if created else None

    @staticmethod
    async def _update_appliance_group(
        login: AlexaLogin,
        group_id: str,
        changes: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> bool:
        """Write changed fields of a group and send the rest back unchanged.

        The read and the write hold the group lock of the account, so another
        change cannot write in between and be undone. ``changes`` can also be
        a function of the group document that was read, for changes that
        depend on it. If that function returns None, nothing is written.
        """
        async with AlexaAPI._appliance_group_lock(login):
            groups = await AlexaAPI.get_appliance_groups(login)
            group = next(
                (g for g in groups or [] if g.get("groupId") == group_id), None
            )
            if group is None:
                _LOGGER.debug(
                    "%s: Smart-home group %s not found",
                    hide_email(login.email),
                    group_id,
                )
                return False
            fields = changes(group) if callable(changes) else changes
            if fields is None:
                return False
            response = await AlexaAPI._static_request(
                "put",
                login,
                AlexaAPI._appliance_group_uri(group_id),
                data={**group, **fields},
            )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def set_appliance_group_members(
        login: AlexaLogin, group_id: str, appliance_ids: list[str]
    ) -> bool:
        """Replace the members of a smart-home group (room).

        The group is read again right before writing, and only ``applianceIds``
        changes; the rest of Amazon's group document is sent back as it came.
        Members of that document that are not ``applianceId`` strings, such as
        an Echo stored as ``{dsn, deviceType}``, cannot be passed in, so they
        are kept after the new members instead of being removed. An empty
        ``appliance_ids`` therefore removes every ``applianceId`` string and
        keeps the structured members. Other fields such as ``dmsEndpoints``
        are sent back unchanged.

        A missing or null ``applianceIds`` counts as an empty list. If it is
        anything other than a list, nothing is written.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            group_id (str): ``groupId`` of the group
            appliance_ids (list[str]): New members, as ``applianceId`` values.
                Duplicates are dropped, the order is kept.

        Returns:
            True if Amazon accepted the change, False if the group does not
            exist, its ``applianceIds`` is not a list or the request failed.

        """
        if not group_id:
            return False
        members = list(dict.fromkeys(appliance_ids))

        def replace_members(group: dict[str, Any]) -> dict[str, Any] | None:
            current = group.get("applianceIds")
            if current is None:
                current = []
            elif not isinstance(current, list):
                _LOGGER.warning(
                    "%s: Smart-home group %s has applianceIds of type %s, "
                    "not changing its members",
                    hide_email(login.email),
                    group_id,
                    type(current).__name__,
                )
                return None
            kept = [member for member in current if not isinstance(member, str)]
            return {"applianceIds": [*members, *kept]}

        return await AlexaAPI._update_appliance_group(login, group_id, replace_members)

    @staticmethod
    @_catch_all_exceptions
    async def rename_appliance_group(
        login: AlexaLogin, group_id: str, name: str
    ) -> bool:
        """Rename a smart-home group (room) and keep its members.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            group_id (str): ``groupId`` of the group
            name (str): New name

        Returns:
            True if Amazon accepted the change, False if the name is empty, the
            group does not exist or the request failed.

        """
        if not group_id or not name:
            return False
        return await AlexaAPI._update_appliance_group(login, group_id, {"name": name})

    @staticmethod
    @_catch_all_exceptions
    async def delete_appliance_group(login: AlexaLogin, group_id: str) -> bool:
        """Delete a smart-home group (room). Its devices are kept.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            group_id (str): ``groupId`` of the group

        Returns:
            True if Amazon accepted the request.

        """
        if not group_id:
            return False
        async with AlexaAPI._appliance_group_lock(login):
            response = await AlexaAPI._static_request(
                "delete", login, AlexaAPI._appliance_group_uri(group_id)
            )
        return response is not None

    @staticmethod
    async def _multiroom_group_request(
        method: str,
        login: AlexaLogin,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> ClientResponse | None:
        """Use the Alexa app's WHAFES host, without following login redirects.

        The ElementsWHA client uses its environment's endpoint.baseUri.
        AlexaPy discovers the equivalent regional website API base from
        /api/endpoints. A rejected mutation must never be blindly retried.
        """
        base = URL(await AlexaAPI._get_alexa_api_base(login))
        allowed_hosts = {URL(url).host for url in ALEXA_API_BASE.values()}
        if login.url in LIST_MARKETPLACE_IDS:
            allowed_hosts.add(f"alexa.{login.url}")
        if (
            base.scheme != "https"
            or base.host not in allowed_hosts
            or base.port != 443
            or base.user is not None
            or base.password is not None
            or base.path not in ("", "/")
            or base.query_string
            or base.fragment
        ):
            raise ValueError("Unexpected Alexa website API endpoint")
        if login.close_requested:
            raise AlexapyLoginCloseRequested()
        if login.status and not login.status.get("login_successful"):
            raise AlexapyLoginError("Login error detected; not contacting API")
        await login._refresh_session_if_expired()
        if login.session.closed:
            raise AlexapyLoginError("Session is closed")

        # Callers escape dynamic path segments before passing them here.
        # Preserve that encoding instead of turning %2F into %252F.
        url = base.with_path(path, encoded=True).update_query(query)
        response = await send_request(
            login.session,
            method,
            url,
            login,
            RequestProfile.AUXILIARY_API,
            data=data,
            allow_redirects=False,
        )
        # A failed read can be safely retried after reauthentication. Mutations
        # must not be automatically repeated, even after a 401 response.
        session_verified = response.status == 401 and await login.test_loggedin()
        if session_verified and method.lower() in {"get", "head"}:
            response = await send_request(
                login.session,
                method,
                url,
                login,
                RequestProfile.AUXILIARY_API,
                data=data,
                allow_redirects=False,
            )
        if session_verified and response.status == 401:
            # The login was just verified, so only this API host rejects the
            # request. Report a failure without marking the whole login failed.
            _LOGGER.debug(
                "%s: Discovered API host rejected a verified login",
                hide_email(login.email),
            )
            return None
        if response.status >= 400:
            return await AlexaAPI._process_response(response, login)
        if not 200 <= response.status < 300:
            return None
        return await AlexaAPI._process_response(response, login)

    @staticmethod
    @_catch_all_exceptions
    async def get_multiroom_spaces(
        login: AlexaLogin,
    ) -> list[dict[str, Any]] | None:
        """List selectable smart-home device groups and their WHA `spaceId`.

        The official app's useDeviceGroup supplies a DeviceGroup, which
        convertDeviceGroupToApplianceGroup maps to `entityId` using the last
        dot-separated ID segment (Hermes 293344, 291555, 293397). The group
        creator uses that entityId, not the ID of an Alexa home/premises.
        """
        response = await AlexaAPI._graphql_request(login, GQL_MULTIROOM_SPACES)
        document, valid = await get_json_value(response, None, dict)
        if not valid or document.get("errors"):
            return None
        result = document.get("data")
        groups = result.get("listDeviceGroups") if isinstance(result, dict) else None
        items = groups.get("deviceGroups") if isinstance(groups, dict) else None
        if not isinstance(items, list) or groups.get("completeResult") is not True:
            return None
        pagination = groups.get("paginationInfo")
        if not isinstance(pagination, dict) or pagination.get("nextToken"):
            return None
        spaces: list[dict[str, Any]] = []
        for item in items:
            if not (
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and item["id"].startswith(ALEXA_ENDPOINT_GROUP_ACI_PREFIX)
            ):
                return None
            group_id = item["id"]
            # The app derives entityId from deviceGroup.id.split(".").pop().
            space_id = group_id.rsplit(".", 1)[-1]
            if not space_id or len(space_id) > 50:
                return None
            friendly_name = item.get("friendlyName")
            value = (
                friendly_name.get("value") if isinstance(friendly_name, dict) else None
            )
            name = value.get("text") if isinstance(value, dict) else None
            spaces.append(
                {
                    **item,
                    "name": name if isinstance(name, str) else "",
                    "spaceId": space_id,
                }
            )
        return spaces

    @staticmethod
    @_catch_all_exceptions
    async def get_multiroom_grouping_devices(
        login: AlexaLogin, *, premise_id: str | None = None
    ) -> dict[str, Any] | list[Any] | None:
        """Discover the app's WHA-capable devices for multiroom grouping.

        The official grouping screen calls GetDevices with clusterType
        "cluster" and showTuple enabled. In multi-premises accounts the
        device picker also passes the selected premises ID (Hermes 293273,
        293274, 41040). Return the raw server document, including capability
        and availability information, without guessing from hardware models.
        """
        if premise_id is not None and (
            not isinstance(premise_id, str) or not premise_id
        ):
            return None
        query = {"showTuple": "true", "clusterType": MULTIROOM_DEVICE_CLUSTER_TYPE}
        if premise_id is not None:
            query["premiseId"] = premise_id
        response = await AlexaAPI._multiroom_group_request(
            "get", login, "/api/wholeHomeAudio/v1/devices", query=query
        )
        value, valid = await get_json_value(response, None, (dict, list))
        return value if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def get_multiroom_music_groups(
        login: AlexaLogin,
    ) -> list[dict[str, Any]] | None:
        """List multiroom music groups, not smart-home appliance rooms.

        The app's group-management screen calls WHAFES GetGroups without a
        type filter and selects music groups from the returned group list.
        Other clusters, such as stereo pairs, are excluded here.
        Returns None when the response is unavailable or malformed.
        """
        response = await AlexaAPI._multiroom_group_request(
            "get", login, "/api/wholeHomeAudio/v1/groups"
        )
        groups, valid = await get_json_value(response, "groups", list)
        if not valid or not all(isinstance(group, dict) for group in groups):
            return None
        return [
            group
            for group in groups
            if group.get("clusterType") == MULTIROOM_MUSIC_GROUP_TYPE
        ]

    @staticmethod
    @_catch_all_exceptions
    async def create_multiroom_music_group(
        login: AlexaLogin,
        name: str,
        members: list[dict[str, Any]],
        *,
        space_id: str,
    ) -> dict[str, Any] | None:
        """Create a music group associated with a selected smart-home device group.

        Pass its `spaceId` from get_multiroom_spaces, not a Home.id or full
        endpointGroup ACI. Hermes 293397 uses currentSpaceGroup.entityId for
        this field; 114696/114697 define the V2 payload and member schema.
        """
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(space_id, str)
            or not space_id
            or space_id.strip() != space_id
            or "." in space_id
            or len(space_id) > 50
            or not 2 <= len(members) <= MULTIROOM_GROUP_MAX_MEMBERS
        ):
            return None
        payload_members: list[dict[str, str]] = []
        serials: set[str] = set()
        for member in members:
            if not isinstance(member, dict):
                return None
            serial = member.get("dsn") or member.get("serialNumber")
            device_type = member.get("deviceType")
            if (
                not all(
                    isinstance(value, str) and value for value in (serial, device_type)
                )
                or serial in serials
            ):
                return None
            serials.add(serial)
            payload_members.append(
                {"dsn": serial, "deviceType": device_type, "speakerChannel": "ALL"}
            )

        # The app obtains spaceId from a selected DeviceGroup, never from a
        # Home.id suffix. Confirm that selection before making a mutation.
        spaces = await AlexaAPI.get_multiroom_spaces(login)
        if spaces is not None and any(
            space.get("spaceId") == space_id for space in spaces
        ):
            before = await AlexaAPI.get_multiroom_music_groups(login)
        else:
            before = None
        if before is None or any(group.get("name") == name for group in before):
            return None
        existing_ids = {group.get("id") for group in before}
        # The modern Fuji flow builds this exact CreateGroupV2 request.
        # `groupId` is null for a new group, and each speaker uses channel ALL.
        payload = {
            "groupType": MULTIROOM_MUSIC_GROUP_TYPE,
            "groupId": None,
            "name": name,
            "spaceId": space_id,
            "device3PDASelected": False,
            "members": payload_members,
        }
        response = await AlexaAPI._multiroom_group_request(
            "post", login, "/api/wholeHomeAudio/v2/groups", data=payload
        )
        if response is not None:
            # The app refreshes the group list instead of assuming the create
            # response includes the new group or its assigned ID. A concurrent
            # creation with the same name makes identification ambiguous.
            after = await AlexaAPI.get_multiroom_music_groups(login)
            if after is not None:
                matches = [
                    group
                    for group in after
                    if group.get("name") == name
                    and group.get("id") not in existing_ids
                    and group.get("id") not in (None, MULTIROOM_GROUP_DRAFT_ID)
                ]
                if len(matches) == 1:
                    return matches[0]
        return None

    @staticmethod
    @_catch_all_exceptions
    async def delete_multiroom_music_group(login: AlexaLogin, group_id: str) -> bool:
        """Delete an existing music group using the app's Lemur API.

        Fetch the actual group first: the app sends its complete core fields,
        not just the ID. Never delete stereo/home-theater groups through this
        music-group convenience function.
        """
        if not group_id or group_id == MULTIROOM_GROUP_DRAFT_ID:
            return False
        before = await AlexaAPI.get_multiroom_music_groups(login)
        if before is None:
            return False
        group = next(
            (
                item
                for item in before
                if item.get("id") == group_id
                and item.get("clusterType") == MULTIROOM_MUSIC_GROUP_TYPE
            ),
            None,
        )
        if group is None or not all(
            key in group for key in ("name", "members", "clusterType")
        ):
            return False
        # In the official app, DeleteAudioGroup receives the group together
        # with a requestContext. UI-specific ingress source and metricUUID are
        # undefined unless provided by its caller; JSON omits those values.
        payload = {
            **{key: group[key] for key in ("id", "name", "members", "clusterType")},
            "requestContext": {
                "platform": "APP",
                "category": None,
                "ingressMetadata": {},
            },
        }
        response = await AlexaAPI._multiroom_group_request(
            "delete",
            login,
            f"/api/lemur/tail/{urllib.parse.quote(group_id, safe='')}",
            data=payload,
        )
        if response is None:
            return False
        after = await AlexaAPI.get_multiroom_music_groups(login)
        return after is not None and not any(
            item.get("id") == group_id for item in after
        )

    @staticmethod
    @_catch_all_exceptions
    async def discover_appliances(login: AlexaLogin) -> bool:
        """Ask Alexa to search for new smart-home devices.

        This is the device search of the Alexa app. Echo devices with a
        built-in Zigbee hub search as well, so the search can add devices
        that were not in the account before, for example lamps paired with
        an Echo. New devices are not in any group.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin

        Returns:
            True if Amazon started the discovery. New devices appear later in
            ``get_devices_gql``.

        """
        response = await AlexaAPI._static_request(
            "post", login, "/api/phoenix/discovery"
        )
        return response is not None

    @staticmethod
    async def _endpoint_mutation(
        login: AlexaLogin, query: str, variables: dict[str, Any], field: str
    ) -> dict[str, Any] | None:
        """Run a smart-home GraphQL mutation and return its result object.

        Amazon reports rejected mutations with HTTP 200 and an ``errors`` list,
        so a response with errors counts as failed.
        """
        response = await AlexaAPI._graphql_request(login, query, variables=variables)
        body, valid = await get_json_value(response, None, dict)
        if not valid:
            return None
        if body.get("errors"):
            _LOGGER.debug(
                "%s: GraphQL %s failed: %s",
                hide_email(login.email),
                field,
                body["errors"],
            )
            return None
        data = body.get("data")
        result = data.get(field) if isinstance(data, dict) else None
        return result if isinstance(result, dict) else None

    @staticmethod
    @_catch_all_exceptions
    async def set_endpoint_friendly_name(
        login: AlexaLogin, endpoint_id: str, name: str
    ) -> bool:
        """Rename a smart-home device.

        Amazon rejects some names, for example names with an underscore; the
        device then keeps its old name.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            endpoint_id (str): Endpoint ``id`` from ``get_devices_gql``
                (``amzn1.alexa.endpoint...``), not the ``applianceId``
            name (str): New name

        Returns:
            True if Amazon accepted the new name.

        """
        if not endpoint_id or not name:
            return False
        result = await AlexaAPI._endpoint_mutation(
            login,
            GQL_SET_ENDPOINT_FRIENDLY_NAME,
            {"input": {"endpointId": endpoint_id, "friendlyName": name}},
            "setEndpointFriendlyName",
        )
        return result is not None

    @staticmethod
    @_catch_all_exceptions
    async def set_endpoint_enabled(
        login: AlexaLogin, endpoint_id: str, enabled: bool
    ) -> bool:
        """Enable or disable a smart-home device.

        A disabled device stays in the account, but Alexa does not control it.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            endpoint_id (str): Endpoint ``id`` from ``get_devices_gql``
            enabled (bool): True to enable, False to disable

        Returns:
            True if Amazon accepted the change.

        """
        if not endpoint_id:
            return False
        result = await AlexaAPI._endpoint_mutation(
            login,
            GQL_SET_ENDPOINT_ENABLEMENT,
            {
                "input": {
                    "endpointId": endpoint_id,
                    "enablement": "ENABLED" if enabled else "DISABLED_BY_CUSTOMER",
                }
            },
            "setEndpointEnablement",
        )
        return result is not None and not result.get("error")

    @staticmethod
    @_catch_all_exceptions
    async def forget_endpoint(login: AlexaLogin, endpoint_id: str) -> bool:
        """Delete (forget) a smart-home device from the account.

        The request does not set ``allowDmsBackedEndpoint``, so it is not meant
        for Echo devices and other endpoints registered with Amazon.

        Args:
            login (AlexaLogin): Successfully logged in AlexaLogin
            endpoint_id (str): Endpoint ``id`` from ``get_devices_gql``

        Returns:
            True if Amazon accepted the request.

        """
        if not endpoint_id:
            return False
        result = await AlexaAPI._endpoint_mutation(
            login,
            GQL_FORGET_ENDPOINT,
            {"input": {"endpointId": endpoint_id}},
            "forgetEndpoint",
        )
        return result is not None

    @staticmethod
    def _should_skip_notifications(email: str, now: float) -> bool:
        """Return True if we should skip notifications due to cooldown."""
        if not hasattr(AlexaAPI, "_notif_last_call"):
            AlexaAPI._notif_last_call = {}

        last = AlexaAPI._notif_last_call.get(email, 0.0)
        cooldown = 10
        if now - last < cooldown:
            _LOGGER.debug(
                "%s: Skipping alexapy get_notifications; last %.1fs ago (cooldown %ss)",
                hide_email(email),
                now - last,
                cooldown,
            )
            return True

        AlexaAPI._notif_last_call[email] = now
        return False

    @staticmethod
    @_catch_all_exceptions
    async def get_notifications(login: AlexaLogin) -> list[dict[str, Any]] | None:
        """Get Alexa notifications using discovered API base."""
        email = login.email
        now = time.time()

        if AlexaAPI._should_skip_notifications(email, now):
            return None

        session = login.session
        if session.closed:
            raise AlexapyLoginError("Session is closed")

        # 🔹 Use discovered base instead of hard-coded NA
        api_base = await AlexaAPI._get_alexa_api_base(login)
        ts = int(time.time() * 1000)
        url = (
            URL(api_base)
            .with_path("/api/notifications")
            .update_query({"cached": "true", "_": str(ts)})
        )

        try:
            response = await send_request(
                session, "get", url, login, RequestProfile.NOTIFICATIONS_PITANGUI
            )
            body = await response.text()
        except ClientConnectionError as exc:
            raise AlexapyConnectionError(str(exc)) from exc

        if response.status == 401:
            login.status["login_successful"] = False
            raise AlexapyLoginError(response.reason)
        if response.status >= 400:
            return None

        with contextlib.suppress(ValueError):
            payload = json.loads(body)
            if isinstance(payload, dict):
                notifications = payload.get("notifications")
                if isinstance(notifications, list):
                    return notifications
        return None

    @staticmethod
    @_catch_all_exceptions
    async def set_notifications(login: AlexaLogin, data) -> dict[str, Any] | None:
        """Update Alexa notification.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        data : Data to pass to notifications

        Returns json

        """
        response = await AlexaAPI._static_request(
            "put", login, "/api/notifications", data=data
        )
        # _LOGGER.debug("%s: Response: %s", hide_email(login.email),
        #               response.json(content_type=None))
        response_json, *_ = await get_json_value(response, None, dict)
        return response_json

    @staticmethod
    def _list_domain(domain: str) -> str:
        """Resolve a supported retail domain, including the legacy Mexico alias."""
        domain = "amazon.com.mx" if domain == "amazon.mx" else domain
        if domain not in LIST_MARKETPLACE_IDS:
            raise ValueError("Unsupported Amazon marketplace")
        return domain

    @staticmethod
    def _list_locale(domain: str) -> str:
        """Resolve the locale of a validated retail domain."""
        return LOCALE_KEY[
            ".mx" if domain == "amazon.com.mx" else domain.removeprefix("amazon")
        ]

    @staticmethod
    async def _list_retail_domain(login: AlexaLogin) -> str:
        """Discover the account's retail host using the existing session transport."""
        fallback = AlexaAPI._list_domain(login.url)
        domain = getattr(login, "_alexa_lists_retail_domain", None)
        if domain and not (login.expires_in and login.expires_in <= time.time()):
            return AlexaAPI._list_domain(domain)

        response = await AlexaAPI._static_request("get", login, "/api/endpoints")
        endpoints, valid = await get_json_value(response, None, dict)
        if not valid:
            return fallback
        retail_url = endpoints.get("retailUrl")
        retail_domain = endpoints.get("retailDomain")
        if retail_url is not None:
            if not isinstance(retail_url, str):
                raise ValueError("Invalid Amazon retail URL")
            url = URL(retail_url)
            if (
                url.scheme != "https"
                or not url.host
                or url.user is not None
                or url.password is not None
                or url.port != 443
                or url.path not in ("", "/")
                or url.query_string
                or url.fragment
                or not url.host.startswith("www.")
            ):
                raise ValueError("Invalid Amazon retail URL")
            domain = AlexaAPI._list_domain(url.host.removeprefix("www."))
            if retail_domain is not None and (
                not isinstance(retail_domain, str)
                or AlexaAPI._list_domain(retail_domain) != domain
            ):
                raise ValueError("Inconsistent Amazon retail endpoints")
        elif isinstance(retail_domain, str):
            domain = AlexaAPI._list_domain(retail_domain)
        elif retail_domain is not None:
            raise ValueError("Invalid Amazon retail domain")
        else:
            return fallback
        login._alexa_lists_retail_domain = domain
        return domain

    @staticmethod
    async def _lists_request(
        method: str,
        login: AlexaLogin,
        path: str = "",
        data: dict[str, Any] | Callable[[str], dict[str, Any]] | None = None,
        query: dict[str, str | int] | None = None,
    ) -> ClientResponse | None:
        """Send a Syrup v2 request using OAuth; cookies alone are insufficient.

        Mutations are not automatically replayed.
        """
        if login.close_requested:
            raise AlexapyLoginCloseRequested()
        if login.status and not login.status.get("login_successful"):
            raise AlexapyLoginError("Login unsuccessful")
        if login.session is None or login.session.closed:
            raise AlexapyLoginError("List API requires an active OAuth session")
        domain = await AlexaAPI._list_retail_domain(login)
        locale = AlexaAPI._list_locale(domain)
        metadata = {
            "requestType": "ALEXA_APP",
            "applicationName": "AlexaApp",
            "localeInfo": {
                "marketplaceId": locale.split("_")[1],
                "localeId": locale,
                "marketplaceObfuscatedId": LIST_MARKETPLACE_IDS[domain],
            },
        }
        url = URL(
            f"https://www.{domain}/alexashoppinglists/api/v2/lists{path}",
            encoded=True,
        ).update_query(query)
        if callable(data):
            data = data(domain)
        # Discovery uses the shared OAuth refresh flow. Coordinate with other
        # requests so the token/session cannot change while sending this request.
        async with login._oauth_lock:
            if login.close_requested:
                raise AlexapyLoginCloseRequested()
            if login.status and not login.status.get("login_successful"):
                raise AlexapyLoginError("Login unsuccessful")
            session = login.session
            if (
                session is None
                or session.closed
                or not login.access_token
                or (login.expires_in and login.expires_in <= time.time())
            ):
                raise AlexapyLoginError("List API requires an active OAuth session")
            try:
                response = await send_request(
                    session,
                    method,
                    url,
                    login,
                    RequestProfile.SYRUP_LISTS,
                    data=data,
                    overrides={"x-amzn-as-metadata": json.dumps(metadata)},
                    timeout=ClientTimeout(total=30),
                )
                # Consume the body even for successful deletes or rejected writes.
                try:
                    await response.read()
                except BaseException:
                    response.close()
                    raise
                if method == "delete" or response.status >= 300:
                    response.release()
            except TimeoutError as exc:
                raise AlexapyConnectionError from exc
        if 300 <= response.status < 400:
            return None
        return await AlexaAPI._process_response(response, login)

    @staticmethod
    def _list_aggregates(
        domain: str, *, discovery: bool = False
    ) -> list[dict[str, Any]]:
        """Build list metadata projections used by the mobile client."""
        marketplace = LIST_MARKETPLACE_IDS[domain]
        shareable = {
            "type": "shareableInfo",
            "marketplaceId": marketplace,
            "clientId": "AlexaApp",
        }
        if discovery:
            return [
                {"type": "listCategories"},
                {"type": "categoryOverride"},
                shareable,
                {"type": "sharedListOwnerInfo"},
                {"type": "collaboratorInfo"},
                {"type": "totalActiveItemsCount"},
            ]
        return [
            {"type": "listCategories"},
            shareable,
            {
                "type": "keywordRecommendations",
                "clientId": "AlexaApp",
                "marketplaceId": marketplace,
                "locale": AlexaAPI._list_locale(domain),
            },
            {"type": "totalActiveItemsCount"},
        ]

    @staticmethod
    def _list_id(identifier: str) -> str:
        """Encode an opaque list or item ID as one path segment."""
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("List and item IDs must be nonempty strings")
        if identifier in {".", ".."}:
            raise ValueError("Invalid list or item ID")
        return urllib.parse.quote(identifier, safe="")

    @staticmethod
    def _list_version(version: str | int) -> dict[str, str | int]:
        """Require the previously fetched version for mutations."""
        if (
            isinstance(version, bool)
            or not isinstance(version, (str, int))
            or (isinstance(version, str) and not version.strip())
        ):
            raise ValueError("A list or item version is required")
        return {"version": version}

    @staticmethod
    def _list_name(name: str) -> str:
        """Validate a list or item name without changing its contents."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Name must be a nonempty string")
        return name

    @staticmethod
    async def _list_json(
        response: ClientResponse | None,
        key: str | None = None,
        expected: type = dict,
    ) -> Any:
        """Return a validated successful list API response."""
        if response is None or not 200 <= response.status < 300:
            return None
        value, valid = await get_json_value(response, key, expected)
        return value if valid else None

    @staticmethod
    def _valid_list_record(record: Any, id_key: str) -> bool:
        """Check the identity of a server record without discarding metadata."""
        return (
            isinstance(record, dict)
            and isinstance(record.get(id_key), str)
            and bool(record[id_key].strip())
        )

    @staticmethod
    async def _list_record_response(
        response: ClientResponse | None,
        key: str,
        id_key: str,
        identifier: str | None = None,
    ) -> dict[str, Any] | None:
        """Validate a singular record envelope returned by the service."""
        result = await AlexaAPI._list_json(response)
        if result is None:
            return None
        record = result.get(key)
        if not AlexaAPI._valid_list_record(record, id_key):
            return None
        if identifier is not None and record[id_key] != identifier:
            return None
        return result

    @staticmethod
    def _list_item_projection(domain: str) -> dict[str, Any]:
        """Return the item attributes requested by the Alexa app."""
        return {
            "itemAttributesToProject": [
                "quantity",
                "speakerId",
                "asinInfo",
                "note",
                "dealInfo",
            ],
            "itemAttributesToAggregate": [
                {"type": "categorization"},
                {
                    "type": "speakerInfo",
                    "marketplaceId": LIST_MARKETPLACE_IDS[domain],
                },
            ],
        }

    @staticmethod
    @_catch_all_exceptions
    async def get_lists(
        login: AlexaLogin, *, include_shared: bool = True
    ) -> list[dict[str, Any]] | None:
        """Get shopping, to-do and custom lists with their server metadata.

        Requires an authenticated OAuth access token, not cookies alone.
        With include_shared=False, use the service's default ownership filter.
        """
        if not isinstance(include_shared, bool):
            raise ValueError("include_shared must be a boolean")
        response = await AlexaAPI._lists_request(
            "post",
            login,
            "/fetch",
            data=lambda domain: {
                "listAttributesToAggregate": AlexaAPI._list_aggregates(
                    domain, discovery=True
                ),
                "listOwnershipType": "OWNED_AND_SHARED_LISTS"
                if include_shared
                else None,
            },
        )
        records = await AlexaAPI._list_json(response, "listInfoList", list)
        if records is None or not all(
            AlexaAPI._valid_list_record(record, "listId") for record in records
        ):
            return None
        return records

    @staticmethod
    @_catch_all_exceptions
    async def get_list(login: AlexaLogin, list_id: str) -> dict[str, Any] | None:
        """Fetch a response envelope containing listInfo and its current version."""
        response = await AlexaAPI._lists_request(
            "post",
            login,
            f"/{AlexaAPI._list_id(list_id)}/fetch",
            data={"listAttributesToAggregate": [{"type": "totalActiveItemsCount"}]},
        )
        return await AlexaAPI._list_record_response(
            response, "listInfo", "listId", list_id
        )

    @staticmethod
    @_catch_all_exceptions
    async def create_list(login: AlexaLogin, name: str) -> dict[str, Any] | None:
        """Create a custom list and return the service response."""
        response = await AlexaAPI._lists_request(
            "post",
            login,
            data={
                "listName": AlexaAPI._list_name(name),
                "listAttributesToAggregate": [{"type": "totalActiveItemsCount"}],
            },
        )
        return await AlexaAPI._list_record_response(response, "listInfo", "listId")

    @staticmethod
    @_catch_all_exceptions
    async def update_list(
        login: AlexaLogin,
        list_id: str,
        version: str | int,
        *,
        name: str | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any] | None:
        """Rename, archive or restore a list using its last fetched version."""
        attributes: list[dict[str, Any]] = []
        if name is not None:
            attributes.append({"type": "listName", "value": AlexaAPI._list_name(name)})
        if archived is not None:
            if not isinstance(archived, bool):
                raise ValueError("archived must be a boolean")
            attributes.append(
                {"type": "listStatus", "value": "ARCHIVED" if archived else "ACTIVE"}
            )
        if not attributes:
            raise ValueError("At least one list attribute must be updated")
        response = await AlexaAPI._lists_request(
            "put",
            login,
            f"/{AlexaAPI._list_id(list_id)}",
            data={"listAttributesToUpdate": attributes},
            query=AlexaAPI._list_version(version),
        )
        return await AlexaAPI._list_json(response)

    @staticmethod
    @_catch_all_exceptions
    async def delete_list(login: AlexaLogin, list_id: str, version: str | int) -> bool:
        """Delete a list using its last fetched version."""
        response = await AlexaAPI._lists_request(
            "delete",
            login,
            f"/{AlexaAPI._list_id(list_id)}",
            query=AlexaAPI._list_version(version),
        )
        return response is not None and 200 <= response.status < 300

    @staticmethod
    @_catch_all_exceptions
    async def get_list_items_page(
        login: AlexaLogin,
        list_id: str,
        *,
        limit: int = 100,
        next_token: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch a page of 1-100 items with its original continuation token."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if next_token is not None and (
            not isinstance(next_token, str) or not next_token
        ):
            raise ValueError("next_token must be a nonempty string")

        def data(domain: str) -> dict[str, Any]:
            payload = AlexaAPI._list_item_projection(domain)
            payload["listAttributesToAggregate"] = AlexaAPI._list_aggregates(domain)
            if next_token is not None:
                payload["nextToken"] = next_token
            return payload

        response = await AlexaAPI._lists_request(
            "post",
            login,
            f"/{AlexaAPI._list_id(list_id)}/items/fetch",
            data=data,
            query={"limit": limit},
        )
        return await AlexaAPI._list_json(response)

    @staticmethod
    @_catch_all_exceptions
    async def get_list_items(
        login: AlexaLogin,
        list_id: str,
        *,
        limit: int = 100,
        max_pages: int | None = None,
    ) -> list[dict[str, Any]] | None:
        """Fetch all pages, returning None if the list is incomplete.

        ``limit`` is the page size (1-100), not the maximum total item count.
        By default pagination continues until the server stops returning a
        continuation token. Callers may optionally specify a page budget.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if max_pages is not None and (type(max_pages) is not int or max_pages <= 0):
            raise ValueError("max_pages must be a positive integer or None")
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        token = None
        pages = 0
        while max_pages is None or pages < max_pages:
            page = await AlexaAPI.get_list_items_page(
                login, list_id, limit=limit, next_token=token
            )
            pages += 1
            if page is None:
                return None
            records = page.get("itemInfoList")
            if not isinstance(records, list) or not all(
                AlexaAPI._valid_list_record(record, "itemId") for record in records
            ):
                return None
            items.extend(records)
            token = page.get("nextToken")
            if token is None or token == "":
                return items
            if not isinstance(token, str) or token in seen:
                return None
            seen.add(token)
        return None

    @staticmethod
    @_catch_all_exceptions
    async def get_list_item(
        login: AlexaLogin, list_id: str, item_id: str
    ) -> dict[str, Any] | None:
        """Fetch a response envelope containing itemInfo and its current version."""
        response = await AlexaAPI._lists_request(
            "post",
            login,
            f"/{AlexaAPI._list_id(list_id)}/items/{AlexaAPI._list_id(item_id)}/fetch",
            data=AlexaAPI._list_item_projection,
        )
        return await AlexaAPI._list_record_response(
            response, "itemInfo", "itemId", item_id
        )

    @staticmethod
    @_catch_all_exceptions
    async def create_list_items(
        login: AlexaLogin, list_id: str, names: list[str]
    ) -> dict[str, Any] | None:
        """Create keyword items in bulk; preserve per-item failures in the response.

        The service creates nothing when one request carries too many items, so
        the names are sent in requests of at most ``LIST_ITEMS_PER_REQUEST``.
        Up to that many names take one request and return its envelope as is.
        For more, the envelopes are merged in order: ``itemInfoList`` and
        ``failures`` hold the records of every request, and the other keys come
        from the first one. When a later request is rejected, no further request
        is sent, and its names and the remaining ones are reported in
        ``failures`` as ``{"itemName": name, "errorType":
        LIST_ITEMS_REQUEST_FAILED}``. Returns None when the first request is
        rejected. If a later request raises, earlier ones may already have
        created their items.
        """
        if not isinstance(names, list) or not names:
            raise ValueError("At least one item name is required")
        names = [AlexaAPI._list_name(name) for name in names]
        if len(names) <= LIST_ITEMS_PER_REQUEST:
            return await AlexaAPI._create_list_items_request(login, list_id, names)

        merged: dict[str, Any] | None = None
        for start in range(0, len(names), LIST_ITEMS_PER_REQUEST):
            result = await AlexaAPI._create_list_items_request(
                login, list_id, names[start : start + LIST_ITEMS_PER_REQUEST]
            )
            if result is None:
                if merged is None:
                    return None
                merged["failures"].extend(
                    {"itemName": name, "errorType": LIST_ITEMS_REQUEST_FAILED}
                    for name in names[start:]
                )
                break
            if merged is None:
                merged = {**result, "itemInfoList": [], "failures": []}
            merged["itemInfoList"].extend(result.get("itemInfoList", []))
            merged["failures"].extend(result.get("failures", []))
        return merged

    @staticmethod
    async def _create_list_items_request(
        login: AlexaLogin, list_id: str, names: list[str]
    ) -> dict[str, Any] | None:
        """Send one bulk request and validate its envelope."""

        def data(domain: str) -> dict[str, Any]:
            return {
                "items": [
                    {
                        "itemType": "KEYWORD",
                        "itemName": name,
                        "itemAttributesToCreate": [{"type": "speakerId"}],
                        "itemAttributesToAggregate": AlexaAPI._list_item_projection(
                            domain
                        )["itemAttributesToAggregate"],
                    }
                    for name in names
                ]
            }

        response = await AlexaAPI._lists_request(
            "post",
            login,
            f"/{AlexaAPI._list_id(list_id)}/items",
            data=data,
        )
        result = await AlexaAPI._list_json(response)
        if result is None:
            return None
        records = result.get("itemInfoList", [])
        failures = result.get("failures", [])
        if "itemInfoList" not in result and "failures" not in result:
            return None
        if not isinstance(records, list) or not all(
            AlexaAPI._valid_list_record(record, "itemId") for record in records
        ):
            return None
        if not isinstance(failures, list):
            return None
        return result

    @staticmethod
    @_catch_all_exceptions
    async def add_list_item(
        login: AlexaLogin, list_id: str, name: str
    ) -> dict[str, Any] | None:
        """Add one keyword item, returning the bulk API's response envelope."""
        return await AlexaAPI.create_list_items(login, list_id, [name])

    @staticmethod
    @_catch_all_exceptions
    async def update_list_item(
        login: AlexaLogin,
        list_id: str,
        item_id: str,
        version: str | int,
        *,
        name: str | None = None,
        completed: bool | None = None,
        note: str | None = None,
        quantity: str | int | float | None = None,
    ) -> dict[str, Any] | None:
        """Update an item; empty note or quantity removes that optional attribute."""
        attributes: list[dict[str, Any]] = []
        remove: list[str] = []
        if name is not None:
            attributes.append({"type": "itemName", "value": AlexaAPI._list_name(name)})
        if completed is not None:
            if not isinstance(completed, bool):
                raise ValueError("completed must be a boolean")
            attributes.append(
                {"type": "itemStatus", "value": "COMPLETE" if completed else "ACTIVE"}
            )
        if note is not None and not isinstance(note, str):
            raise ValueError("note must be a string")
        if quantity is not None and quantity != "":
            if isinstance(quantity, bool) or not isinstance(
                quantity, (str, int, float)
            ):
                raise ValueError("quantity must be a finite number or numeric string")
            try:
                numeric_quantity = float(quantity)
            except (ValueError, OverflowError) as exc:
                raise ValueError(
                    "quantity must be a finite number or numeric string"
                ) from exc
            if not math.isfinite(numeric_quantity):
                raise ValueError("quantity must be a finite number or numeric string")
        for key, value in (("note", note), ("quantity", quantity)):
            if value == "":
                remove.append(key)
            elif value is not None:
                attributes.append({"type": key, "value": value})
        if not attributes and not remove:
            raise ValueError("At least one item attribute must be updated")
        response = await AlexaAPI._lists_request(
            "put",
            login,
            f"/{AlexaAPI._list_id(list_id)}/items/{AlexaAPI._list_id(item_id)}",
            data={
                "itemAttributesToUpdate": attributes,
                "itemAttributesToRemove": remove,
            },
            query=AlexaAPI._list_version(version),
        )
        return await AlexaAPI._list_json(response)

    @staticmethod
    @_catch_all_exceptions
    async def delete_list_item(
        login: AlexaLogin, list_id: str, item_id: str, version: str | int
    ) -> bool:
        """Delete an item using its last fetched version."""
        response = await AlexaAPI._lists_request(
            "delete",
            login,
            f"/{AlexaAPI._list_id(list_id)}/items/{AlexaAPI._list_id(item_id)}",
            query=AlexaAPI._list_version(version),
        )
        return response is not None and 200 <= response.status < 300

    @staticmethod
    def _http2_push_resources(message: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """Yield decoded metadata records from an HTTP/2 push directive."""
        directive = message.get("directive") if isinstance(message, dict) else None
        payload = directive.get("payload") if isinstance(directive, dict) else None
        updates = payload.get("renderingUpdates") if isinstance(payload, dict) else None
        if not isinstance(updates, list):
            return
        for update in updates:
            if not isinstance(update, dict):
                continue
            metadata = update.get("resourceMetadata")
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except JSONDecodeError:
                    continue
            if isinstance(metadata, dict):
                yield metadata

    @staticmethod
    def is_calendar_schedule_update(message: dict[str, Any]) -> bool:
        """Check whether an HTTP/2 directive invalidates the calendar schedule."""
        return any(
            resource.get("command") == "PUSH_CALENDAR_SCHEDULE_UPDATE"
            for resource in AlexaAPI._http2_push_resources(message)
        )

    @staticmethod
    def parse_list_change(message: dict[str, Any]) -> dict[str, Any] | None:
        """Extract a list invalidation event from an Alexa push message.

        The event identifies the affected list/item and its version, not its
        updated contents. Consumers should refetch the affected records.
        """
        if not isinstance(message, dict):
            return None
        command = message.get("command")
        if command not in ("PUSH_LIST_CHANGE", "PUSH_LIST_ITEM_CHANGE"):
            return None
        payload = message.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except JSONDecodeError:
                return None
        if not isinstance(payload, dict):
            return None
        required = ["listId", "eventName"]
        if command == "PUSH_LIST_ITEM_CHANGE":
            required.append("listItemId")
        if not all(isinstance(payload.get(k), str) and payload[k] for k in required):
            return None
        return {**payload, "command": command}

    @staticmethod
    def parse_list_changes(message: dict[str, Any]) -> list[dict[str, Any]]:
        """Decode all list events in a raw Alexa HTTP/2 directive or one command.

        Invalid entries are skipped independently. The caller still owns the
        connection and should reconcile periodically in case events are missed.
        """
        single = AlexaAPI.parse_list_change(message)
        if single is not None:
            return [single]
        events = []
        for resource in AlexaAPI._http2_push_resources(message):
            event = AlexaAPI.parse_list_change(resource)
            if event is not None:
                events.append(event)
        return events

    @staticmethod
    async def _alarm_request(
        method: str,
        login: AlexaLogin,
        uri: str,
        data: dict[str, Any] | None = None,
    ) -> ClientResponse | None:
        """Send a request to the alarms API on the account's alexaApiUrl.

        This API takes the OAuth access token instead of cookies.

        Args:
        method (str): HTTP method
        login (AlexaLogin): Successfully logged in AlexaLogin
        uri (str): Path after /v1/alerts/alarms
        data (dict): JSON body

        Returns the response, or None on failure

        """
        api_url = getattr(login, "_alexa_alarms_api_url", None)
        # Going through _static_request again also refreshes an expired token.
        if not api_url or (login.expires_in and login.expires_in - time.time() < 0):
            response = await AlexaAPI._static_request("get", login, "/api/endpoints")
            api_url, valid = await get_json_value(response, "alexaApiUrl", str)
            if not valid:
                return None
            api_url = api_url.rstrip("/")
            login._alexa_alarms_api_url = api_url
        url = URL(f"{api_url}/v1/alerts/alarms{uri}")
        if not login.access_token:
            return None
        response = await send_request(
            login.session, method, url, login, RequestProfile.ALARMS, data=data
        )
        _LOGGER.debug(
            "%s: %s %s returned %s:%s",
            hide_email(login.email),
            method,
            url,
            response.status,
            response.reason,
        )
        return await AlexaAPI._process_response(response, login)

    @staticmethod
    @_catch_all_exceptions
    async def create_alarm(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        scheduled_time: str,
        recurrence: dict[str, Any] | None = None,
        sound_id: str | None = None,
    ) -> bool:
        """Create an alarm on a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        scheduled_time (str): First ring in the device's time, as YYYY-MM-DDTHH:MM:SS
        recurrence (dict): Repeat rule, such as {"freq": "DAILY", "byDay": []}
        sound_id (str): Alarm tone id

        Returns True if successful

        """
        trigger: dict[str, Any] = {"scheduledTime": scheduled_time}
        if recurrence:
            trigger["recurrence"] = recurrence
        data: dict[str, Any] = {
            "trigger": trigger,
            "extensions": [],
            "endpointId": f"{serial}@{device_type}",
        }
        if sound_id:
            data["assets"] = [{"type": "TONE", "assetId": sound_id}]
        response = await AlexaAPI._alarm_request("post", login, "", data)
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def enable_alarm(
        login: AlexaLogin,
        notification_index: str,
        scheduled_time: str,
        sound_id: str | None = None,
    ) -> bool:
        """Turn an alarm on.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        notification_index (str): The alarm's notificationIndex
        scheduled_time (str): Next ring in the device's time, as YYYY-MM-DDTHH:MM:SS
        sound_id (str): The alarm's tone id

        Returns True if successful

        """
        data: dict[str, Any] = {
            "trigger": {"scheduledTime": scheduled_time},
            "extensions": [],
        }
        if sound_id:
            data["assets"] = [{"type": "TONE", "assetId": sound_id}]
        response = await AlexaAPI._alarm_request(
            "put", login, f"/{notification_index}/activate", data
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def update_alarm(
        login: AlexaLogin,
        notification_index: str,
        scheduled_time: str,
        recurrence: dict[str, Any] | None = None,
        sound_id: str | None = None,
    ) -> bool:
        """Change the time of an alarm.

        Amazon replaces the alarm's schedule, so pass the recurrence again to
        keep a repeating alarm repeating. The alarm is turned on.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        notification_index (str): The alarm's notificationIndex
        scheduled_time (str): Next ring in the device's time, as YYYY-MM-DDTHH:MM:SS
        recurrence (dict): Repeat rule, such as {"freq": "DAILY", "byDay": []}
        sound_id (str): The alarm's tone id

        Returns True if successful

        """
        trigger: dict[str, Any] = {"scheduledTime": scheduled_time}
        if recurrence:
            trigger["recurrence"] = recurrence
        data: dict[str, Any] = {"trigger": trigger, "extensions": []}
        if sound_id:
            data["assets"] = [{"type": "TONE", "assetId": sound_id}]
        response = await AlexaAPI._alarm_request(
            "put", login, f"/{notification_index}", data
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def disable_alarm(login: AlexaLogin, notification_index: str) -> bool:
        """Turn an alarm off without deleting it.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        notification_index (str): The alarm's notificationIndex

        Returns True if successful

        """
        response = await AlexaAPI._alarm_request(
            "put", login, f"/{notification_index}/cancel"
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def skip_next_alarm(login: AlexaLogin, notification_index: str) -> bool:
        """Request cancellation of the next occurrence of a recurring alarm.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        notification_index (str): The alarm's notificationIndex

        Returns True if the API accepted the request.

        """
        response = await AlexaAPI._alarm_request(
            "put", login, f"/{notification_index}/nextOccurrence/cancel"
        )
        return response is not None and 200 <= response.status < 300

    @staticmethod
    @_catch_all_exceptions
    async def delete_notification(
        login: AlexaLogin, notification: dict[str, Any]
    ) -> bool:
        """Delete an alarm, reminder or timer.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        notification (dict): The notification from get_notifications

        Returns True if successful

        """
        response = await AlexaAPI._static_request(
            "delete",
            login,
            f"/api/notifications/{notification['id']}",
            data=notification,
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_dnd_state(login: AlexaLogin) -> dict[str, Any] | None:
        """Get Alexa DND states.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin

        Returns json

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/dnd/device-status-list",
        )
        response_json, *_ = await get_json_value(response, None, dict)
        return response_json

    @staticmethod
    @_catch_all_exceptions
    async def get_ascending_alarm_states(
        login: AlexaLogin,
    ) -> list[dict[str, Any]] | None:
        """Get whether ascending alarm volume is on for all devices.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin

        Returns list of device states with ascendingAlarmEnabled

        """
        response = await AlexaAPI._static_request("get", login, "/api/ascending-alarm")
        states, valid = await get_json_value(response, "ascendingAlarmModelList", list)
        return states if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def set_ascending_alarm(
        login: AlexaLogin, serial: str, device_type: str, enabled: bool
    ) -> bool:
        """Turn ascending alarm volume on or off for a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        enabled (bool): True to start alarms quietly and get louder

        Returns True if successful

        """
        _LOGGER.debug(
            "%s: Setting ascending alarm of %s to %s",
            hide_email(login.email),
            hide_serial(serial),
            enabled,
        )
        response = await AlexaAPI._static_request(
            "put",
            login,
            f"/api/ascending-alarm/{serial}",
            data={
                "deviceSerialNumber": serial,
                "deviceType": device_type,
                "ascendingAlarmEnabled": enabled,
            },
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_notification_sounds(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        software_version: str,
        notification_type: str = "Alarm",
    ) -> list[dict[str, Any]] | None:
        """Get the sounds a device can use for alarms or timers.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        software_version (str): Device software version
        notification_type (str): "Alarm" or "Timer"

        Returns list of sounds with id and displayName

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/notification/sounds",
            query={
                "deviceType": device_type,
                "deviceSerialNumber": serial,
                "softwareVersion": software_version,
                "alertType": notification_type,
            },
        )
        sounds, valid = await get_json_value(response, "notificationSounds", list)
        return sounds if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def get_default_notification_sound(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        notification_type: str = "Alarm",
    ) -> dict[str, Any] | None:
        """Get the default alarm or timer sound of a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        notification_type (str): "Alarm" or "Timer"

        Returns sound with id and displayName

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/notification/default-sound",
            query={
                "deviceType": device_type,
                "deviceSerialNumber": serial,
                "notificationType": notification_type,
            },
        )
        sound, valid = await get_json_value(response, "defaultNotificationSound", dict)
        return sound if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def set_default_notification_sound(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        sound_id: str,
        notification_type: str = "Alarm",
    ) -> bool:
        """Set the default alarm or timer sound of a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        sound_id (str): Sound id from get_notification_sounds()
        notification_type (str): "Alarm" or "Timer"

        Returns True if successful

        """
        _LOGGER.debug(
            "%s: Setting default %s sound of %s to %s",
            hide_email(login.email),
            notification_type,
            hide_serial(serial),
            sound_id,
        )
        response = await AlexaAPI._static_request(
            "put",
            login,
            "/api/notification/default-sound",
            data={
                "deviceType": device_type,
                "deviceSerialNumber": serial,
                "notificationType": notification_type,
                "soundId": sound_id,
            },
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_notification_states(
        login: AlexaLogin,
    ) -> list[dict[str, Any]] | None:
        """Get the alarm, timer and notification volume of all devices.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin

        Returns list of device states with volumeLevel

        """
        response = await AlexaAPI._static_request(
            "get", login, "/api/device-notification-state"
        )
        states, valid = await get_json_value(response, "deviceNotificationStates", list)
        return states if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def set_notification_volume(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        software_version: str,
        volume: int,
    ) -> bool:
        """Set the "Alarms, Timers and Notifications" volume of a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        software_version (str): Device software version
        volume (int): Volume from 0 to 100

        Returns True if successful

        """
        data = {
            "deviceSerialNumber": serial,
            "deviceType": device_type,
            "softwareVersion": software_version,
            "volumeLevel": volume,
        }
        _LOGGER.debug(
            "%s: Setting notification volume of %s to %s",
            hide_email(login.email),
            hide_serial(serial),
            volume,
        )
        response = await AlexaAPI._static_request(
            "put",
            login,
            f"/api/device-notification-state/{device_type}/{software_version}/{serial}",
            data=data,
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def get_equalizer(
        login: AlexaLogin, serial: str, device_type: str
    ) -> dict[str, Any] | None:
        """Get the bass, mid and treble of a device.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type

        Returns dict with bass, mid and treble

        """
        response = await AlexaAPI._static_request(
            "get", login, f"/api/equalizer/{serial}/{device_type}"
        )
        response_json, valid = await get_json_value(response, None, dict)
        return response_json if valid else None

    @staticmethod
    @_catch_all_exceptions
    async def set_equalizer(
        login: AlexaLogin,
        serial: str,
        device_type: str,
        bass: int,
        mid: int,
        treble: int,
    ) -> bool:
        """Set the bass, mid and treble of a device.

        Amazon sets any band left out to 0, so all three are sent.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin
        serial (str): Device serial number
        device_type (str): Device type
        bass (int): Bass from -6 to 6
        mid (int): Mid from -6 to 6
        treble (int): Treble from -6 to 6

        Returns True if successful

        Raises:
        ValueError: A band is not an integer from -6 to 6; nothing is sent.

        """
        for name, value in (("bass", bass), ("mid", mid), ("treble", treble)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(
                    f"{name} must be an integer from -6 to 6, got {value!r}"
                )
            if not -6 <= value <= 6:
                raise ValueError(f"{name} must be from -6 to 6, got {value}")
        _LOGGER.debug(
            "%s: Setting equalizer of %s to bass %s, mid %s, treble %s",
            hide_email(login.email),
            hide_serial(serial),
            bass,
            mid,
            treble,
        )
        response = await AlexaAPI._static_request(
            "post",
            login,
            f"/api/equalizer/{serial}/{device_type}",
            data={"bass": bass, "mid": mid, "treble": treble},
        )
        return response is not None

    @staticmethod
    @_catch_all_exceptions
    async def clear_history(login: AlexaLogin, items: int = 50) -> bool:
        """Clear entries in history."""
        email = login.email
        response = await AlexaAPI._static_request(
            "get", login, "/api/activities", query={"size": items, "offset": -1}
        )

        completed = True
        activities, *_ = await get_json_value(response, "activities", (list, NoneType))
        if not activities:
            _LOGGER.debug("%s: No history to delete.", hide_email(email))
            return True
        _LOGGER.debug(
            "%s:Attempting to delete %s items from history",
            hide_email(email),
            len(activities),
        )
        for activity in activities:
            if not isinstance(activity, dict) or not activity.get("id"):
                continue
            response = await AlexaAPI._static_request(
                "delete",
                login,
                f"/api/activities/{urllib.parse.quote_plus(activity['id'])}",
            )
            if response is None:
                _LOGGER.debug(
                    ("%s:Unable to connect to Alexa to delete %s"),
                    hide_email(email),
                    activity["id"],
                )
            elif response.status == 404:
                _LOGGER.warning(
                    (
                        "%s:Unable to delete %s: %s: \n"
                        "There is no voice recording to delete. "
                        "Please manually delete the entry in the Alexa app."
                    ),
                    hide_email(email),
                    activity["id"],
                    response.reason,
                )
                completed = False
            elif response.status == 200:
                _LOGGER.debug(
                    "%s: Successfully deleted %s",
                    hide_email(email),
                    activity["id"],
                )
        return completed

    @_catch_all_exceptions
    async def set_background(self, url: str) -> bool:
        """Set background for Echo Show.

        Sets the background to Alexa App Photo with the specific https url.

        Args
        url (URL): valid https url for the image

        Returns
        Whether the command was successful.

        """
        data = {
            "deviceSerialNumber": self._device.device_serial_number,
            "deviceType": self._device._device_type,
            "backgroundImageID": "JqIFZhtBTx25wLGTJGdNGQ",
            "backgroundImageType": "PERSONAL_PHOTOS",
            "backgroundImageURL": url,
        }
        _LOGGER.debug(
            "%s: Setting background of %s to: %s",
            hide_email(self._login.email),
            self._device,
            url,
        )
        if url.startswith("http://"):
            _LOGGER.warning("Background URL should be a valid https image")
        response = await self._post_request("/api/background-image", data=data)
        response_json, *_ = await get_json_value(response, None, dict)
        success = bool(response and response.status == 200)
        _LOGGER.debug(
            "%s: Success: %s Response: %s",
            hide_email(self._login.email),
            success,
            response_json,
        )
        return success

    @staticmethod
    @_catch_all_exceptions
    async def force_logout() -> None:
        """Force logout.

        Raises
            AlexapyLoginError: Raise AlexapyLoginError

        """
        raise AlexapyLoginError("Forced Logout")

    @staticmethod
    @_catch_all_exceptions
    async def ping(login: AlexaLogin) -> dict[str, Any] | None:
        """Ping.

        Args:
        login (AlexaLogin): Successfully logged in AlexaLogin

        Returns json

        """
        response = await AlexaAPI._static_request(
            "get",
            login,
            "/api/ping",
        )
        return await response.json(content_type=None) if response else None
