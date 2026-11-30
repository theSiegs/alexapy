API client modernization
========================

Compared `AlexaPy 35ef15a <https://gitlab.com/keatontaylor/alexapy/-/commit/35ef15a10ffdab19399affa957b1da3ad4bc1c64>`_ with `Alexa Remote f97a934 <https://github.com/Apollon77/alexa-remote/blob/f97a934c2d98508c4c9e2823930adaf35c710ee7/alexa-remote.js>`_.

.. list-table::
   :header-rows: 1
   :widths: 23 20 57

   * - AlexaPy
     - Alexa Remote
     - Implementation
   * - ``_create_session``, OAuth and ``test_loggedin``
     - ``init``, ``generateCookie``, ``refreshCookie``
     - Alexa Remote passes a Chrome browser identity to alexa-cookie2. AlexaPy retains its OAuth WebView and mobile browser login identities and registration version.
   * - ``_get_alexa_api_base``
     - ``getEndpoints`` and initialization
     - Both discover ``websiteApiUrl`` via the marketplace web host. AlexaPy keeps the regional base scoped to notification reads, with cached discovery and a regional fallback. Alexa Remote uses it for general cookie API calls.
   * - ``get_notifications``
     - ``getNotifications``
     - Both use cookie-authenticated GET with cache parameters. AlexaPy uses the same PitanguiBridge identity as its other Alexa API requests and preserves the notification headers and cooldown. Each poll makes one notification request.
   * - ``set_notifications``
     - ``createNotification`` (legacy), ``setNotification``
     - Alexa Remote uses a null or ID path and adjusts payload fields. AlexaPy retains its collection PUT and result contract.
   * - ``delete_notification``
     - ``deleteNotification``
     - Both DELETE the ID path with a body. AlexaPy retains its boolean result.
   * - ``create_alarm``
     - ``createNotification`` (v2)
     - Both POST to ``/v1/alerts/alarms`` on ``alexaApiUrl``.
   * - ``update_alarm``
     - ``setNotificationV2``
     - Both PUT to the notification-index path.
   * - ``enable_alarm``, ``disable_alarm``
     - ``activateNotificationV2``, ``deactivateNotificationV2``
     - Both PUT to the activation or cancellation subpath.
   * - ``skip_next_alarm``
     - ``cancelNotification`` (alarm branch)
     - Both PUT to ``/nextOccurrence/cancel``.
   * - ``_alarm_request``
     - ``httpsGetAuthApi``, ``updateApiBearerToken``
     - Both send the access token directly as the Authorization value. AlexaPy retains its endpoint cache and refresh path.
   * - ``_request``, ``_static_request``
     - ``httpsGet``, ``httpsGetCall``
     - Alexa Remote uses Node HTTPS with explicit cookie and CSRF headers and its own retries. AlexaPy keeps aiohttp, its cookie jar, and endpoint-specific retry policies. Request profiles centralize header construction and dispatch. AlexaPy uses the modern PitanguiBridge UA without a suffix. Auxiliary subdomains and push streams keep their existing identities.

Request behavior
----------------

AlexaPy uses a PitanguiBridge User-Agent for web API requests,
endpoint discovery, regional notification reads, and OAuth alarm requests.
Login and token flows retain their existing identities. The regional
notifications request uses the discovered ``websiteApiUrl``, with a regional
host as the discovery fallback.

Each notification poll makes one notification request with PitanguiBridge.
HTTP 401 follows the normal login error path. Other HTTP errors and malformed
notification responses return ``None``.

Compatibility
-------------

Existing callers can omit the experimental ``AlexaLogin`` keyword arguments.
``experimental_api_user_agent`` and ``experimental_notifications`` are still
accepted for callers that supplied them while testing. They have no effect.
PitanguiBridge API requests require no application configuration.

Diagnostics
-----------

Enable DEBUG logging for ``alexapy.request`` to see the request profile,
method, HTTP status, and known User-Agent recorded by aiohttp. A successful
notification read emits ``profile=NOTIFICATIONS_PITANGUI method=GET status=200``.

When reporting an issue, include the Amazon marketplace, the affected
operation, and relevant ``Alexa API profile=`` lines. Those lines omit
credentials and URLs. Full debug logs can contain authentication data.
