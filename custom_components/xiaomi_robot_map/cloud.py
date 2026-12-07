"""Async client for the Xiaomi cloud API (login, devices, map download).

The protocol is the one used by the official Mi Home app:

* ``account.xiaomi.com`` for the web login (the result is a ``serviceToken``
  cookie scoped to ``*.api.io.mi.com``),
* RC4 encrypted API calls signed with HMAC-SHA1 over the request parameters,
* a plain signed URL for the map blob itself.

Only the endpoints needed to fetch a RRMap are implemented.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
import time
from dataclasses import dataclass
from typing import Any

import aiohttp
from Crypto.Cipher import ARC4
from yarl import URL

from .const import AVAILABLE_COUNTRIES

_LOGGER = logging.getLogger(__name__)

LOGIN_URL = "https://account.xiaomi.com/pass/serviceLogin"
LOGIN_AUTH_URL = "https://account.xiaomi.com/pass/serviceLoginAuth2"
SDK_VERSION = "4.2.29"
TIMEOUT = aiohttp.ClientTimeout(total=30)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=60, sock_read=30)

MAP_URL_ENDPOINT = "/home/getmapfileurl"
MAP_URL_ENDPOINT_V2 = "/v2/home/get_interim_file_url"
DEVICE_LIST_ENDPOINT = "/home/device_list"
HOMES_ENDPOINT = "/v2/homeroom/gethome"
HOME_DEVICES_ENDPOINT = "/v2/home/home_device_list"


class XiaomiCloudError(Exception):
    """Base error for cloud communication."""


class XiaomiAuthError(XiaomiCloudError):
    """Raised when the account credentials are rejected."""

    def __init__(self, message: str, *, code: int | None = None, description: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.description = description or message

    @property
    def detail(self) -> str:
        """Short technical detail for the setup form."""
        if self.code is None:
            return self.description
        return f"{self.code}: {self.description}"


class XiaomiTwoFactorRequired(XiaomiAuthError):
    """Raised when Xiaomi asks for an extra verification step."""

    def __init__(self, url: str) -> None:
        super().__init__(f"additional authentication required: {url}", description="two factor")
        self.url = url


class XiaomiCaptchaRequired(XiaomiAuthError):
    """Raised when Xiaomi wants a captcha, which the UI cannot render."""

    def __init__(self, url: str) -> None:
        super().__init__(f"captcha required: {url}", description="captcha required")
        self.url = url


class XiaomiApiError(XiaomiCloudError):
    """Raised when the cloud answers with an unexpected payload."""


@dataclass(slots=True, frozen=True)
class CloudDevice:
    """A device as reported by the cloud."""

    device_id: str
    name: str
    model: str
    token: str
    country: str
    home_id: int | None = None
    user_id: str | None = None

    @property
    def is_supported(self) -> bool:
        from .const import SUPPORTED_MODEL_PREFIXES

        return self.model.startswith(SUPPORTED_MODEL_PREFIXES)


@dataclass(slots=True, frozen=True)
class CloudHome:
    """A Xiaomi home (used for home sharing accounts)."""

    home_id: int
    owner_id: int


class XiaomiCloudClient:
    """Minimal Xiaomi cloud client tailored to vacuum map extraction."""

    def __init__(
        self,
        session: aiohttp.ClientSession | None,
        username: str | None = None,
        password: str | None = None,
        device_id: str | None = None,
    ) -> None:
        # A private cookie jar keeps this account's login cookies away from the
        # shared Home Assistant session (and from stale cookies of old attempts).
        self._owns_session = session is None
        self._session = session or aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar())
        self._username = username
        self._password = password
        self._agent = _generate_agent()
        self._device_id = device_id or _generate_device_id()
        self._sign: str | None = None
        self._captcha_ick: str | None = None
        self._ssecurity: str | None = None
        self._user_id: str | None = None
        self._c_user_id: str | None = None
        self._pass_token: str | None = None
        self._location: str | None = None
        self._service_token: str | None = None
        self.auth_url: str | None = None
        if hasattr(self._session, "cookie_jar"):
            self._session.cookie_jar.update_cookies(
                {
                    "sdkVersion": "accountsdk-18.8.15",
                    "deviceId": self._device_id,
                }
            )

    # -- properties ------------------------------------------------------

    @property
    def logged_in(self) -> bool:
        return self._service_token is not None

    async def async_close(self) -> None:
        """Release the private HTTP session, if this client created one."""
        if self._owns_session and not self._session.closed:
            await self._session.close()
            self._owns_session = False

    @property
    def user_id(self) -> str | None:
        return self._user_id

    @property
    def device_id(self) -> str:
        """Stable client identifier, reused across logins to look less suspicious."""
        return self._device_id

    # -- login -----------------------------------------------------------

    async def async_login(self) -> None:
        """Log in and obtain a service token."""
        self.auth_url = None
        self._sign = await self._async_login_step_1()
        await self._async_login_step_2()
        await self._async_login_step_3()

    async def async_answer_captcha(self, code: str) -> None:
        """Answer the captcha shown to the user.

        Xiaomi identifies the captcha instance by the ``ick`` cookie that the
        image request sets. ``serviceLogin`` issues a fresh ``ick`` with every new
        challenge, so the challenge's ``ick`` is captured and restored before the
        answer is posted - otherwise the code read from the picture is validated
        against a captcha nobody has seen and every answer comes back as 87001.
        """
        if not self._captcha_ick:
            raise XiaomiCloudError("there is no pending captcha to answer")
        self.auth_url = None
        ick = self._captcha_ick
        # step 1 refreshes _sign, and it may also rotate the jar's `ick`, so the
        # challenge cookie is restored *after* it and sent explicitly as well
        self._sign = await self._async_login_step_1()
        self._use_captcha_cookie()
        await self._async_login_step_2(code, ick=ick)
        await self._async_login_step_3()

    async def async_login_with_token(self, user_id: str, pass_token: str) -> None:
        """Log in with the ``userId``/``passToken`` pair of a browser session.

        This skips the password step (and with it the captcha) entirely: Xiaomi
        hands out a ``serviceToken`` for a valid session cookie pair.
        """
        user_id = user_id.strip()
        pass_token = pass_token.strip()
        if not user_id or not pass_token:
            raise XiaomiAuthError(
                "both userId and passToken are required",
                description="both userId and passToken are required",
            )
        headers = {"User-Agent": self._agent}
        # The password flow sends sdkVersion/deviceId on every account request.
        # Do the same here: Xiaomi treats a bare userId/passToken pair from a
        # different SDK context as a risky login and answers with a captcha.
        cookies = {
            **self._auth_cookies(),
            "userId": user_id,
            "passToken": pass_token,
        }
        try:
            async with self._session.get(
                f"{LOGIN_URL}?sid=xiaomiio&_json=true",
                headers=headers,
                cookies=cookies,
                timeout=TIMEOUT,
            ) as response:
                text = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"unable to reach account.xiaomi.com: {err}") from err

        payload = _to_json(text)
        if not isinstance(payload, dict):
            payload = {}
        if not payload.get("location"):
            code = payload.get("code")
            description = str(payload.get("desc") or payload.get("description") or "")
            captcha_url = payload.get("captchaUrl")
            if captcha_url:
                # A rejected token can still be answered with a captcha. Let the
                # config flow show the challenge instead of a dead-end error text.
                self._remember_captcha(str(captcha_url))
                raise XiaomiCaptchaRequired(_absolute_auth_url(str(captcha_url)))
            if payload.get("notificationUrl"):
                url = str(payload["notificationUrl"])
                self.auth_url = url
                raise XiaomiTwoFactorRequired(url)
            description = description or "token rejected by Xiaomi — copy fresh userId and passToken cookies from account.xiaomi.com"
            _LOGGER.warning(
                "Xiaomi rejected the passToken: code=%s, description=%s", code, description
            )
            raise XiaomiAuthError(
                description,
                code=code if isinstance(code, int) else None,
                description=description,
            )

        self._ssecurity = str(payload.get("ssecurity") or "")
        self._user_id = str(payload.get("userId") or user_id)
        self._c_user_id = str(payload.get("cUserId") or "")
        self._pass_token = payload.get("passToken") or pass_token
        self._location = str(payload["location"])
        await self._async_login_step_3()

    def _use_captcha_cookie(self) -> None:
        """Put the challenge's ``ick`` cookie back into the session."""
        if not self._captcha_ick:
            return
        try:
            self._session.cookie_jar.update_cookies(
                {"ick": self._captcha_ick}, URL("https://account.xiaomi.com/")
            )
        except (AttributeError, TypeError) as err:  # unusual cookie jar
            _LOGGER.debug("Unable to restore the captcha cookie: %s", err)

    def _remember_captcha(self, url: str) -> None:
        """Keep the URL of the captcha just issued (``ick`` comes with its image)."""
        self.auth_url = url
        self._captcha_ick = None

    def _capture_captcha_cookie(self, cookies: Any = None) -> None:
        """Store the ``ick`` cookie: the captcha instance is identified by it."""
        value = None
        if cookies is not None:
            try:
                value = cookies.get("ick").value  # type: ignore[union-attr]
            except (AttributeError, KeyError):
                value = None
        if not value:
            try:
                for cookie in self._session.cookie_jar:
                    if cookie.key == "ick":
                        value = cookie.value
                        break
            except (AttributeError, TypeError) as err:
                _LOGGER.debug("Unable to read the captcha cookie: %s", err)
        self._captcha_ick = value

    def _auth_cookies(self, ick: str | None = None) -> dict[str, str]:
        """Cookies Xiaomi expects on every login request."""
        cookies = {"sdkVersion": SDK_VERSION, "deviceId": self._device_id}
        if ick:
            cookies["ick"] = ick
        return cookies

    async def _async_login_step_1(self) -> str:
        url = f"{LOGIN_URL}?sid=xiaomiio&_json=true"
        headers = {"User-Agent": self._agent}
        try:
            async with self._session.get(
                url, headers=headers, cookies=self._auth_cookies(), timeout=TIMEOUT
            ) as response:
                text = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"unable to reach account.xiaomi.com: {err}") from err
        payload = _to_json(text)
        sign = payload.get("_sign") if isinstance(payload, dict) else None
        if not sign:
            raise XiaomiAuthError("login step 1 failed: no _sign in the response")
        return sign

    async def _async_login_step_2(self, captcha_code: str | None = None, ick: str | None = None) -> None:
        headers = {
            "User-Agent": self._agent,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        params = {
            "sid": "xiaomiio",
            "hash": hashlib.md5((self._password or "").encode()).hexdigest().upper(),
            "callback": "https://sts.api.io.mi.com/sts",
            "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
            "user": self._username or "",
            "_sign": self._sign or "",
            "_json": "true",
        }
        if captcha_code:
            # Xiaomi validates the answer under `captCode` in the form body;
            # sending it as `captchaCode` (the name the login page's JS uses)
            # makes every answer come back as 87001 "wrong code"
            params["captCode"] = captcha_code
        try:
            # the answer must be posted as a form body together with the `ick`
            # cookie of the captcha that produced the picture, otherwise Xiaomi
            # validates it against a different captcha instance
            async with self._session.post(
                LOGIN_AUTH_URL,
                headers=headers,
                cookies=self._auth_cookies(ick),
                data=params,
                allow_redirects=False,
                timeout=TIMEOUT,
            ) as response:
                text = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"unable to reach account.xiaomi.com: {err}") from err

        payload = _to_json(text)
        if not isinstance(payload, dict):
            raise XiaomiAuthError("login step 2 failed: unexpected response")
        _LOGGER.debug(
            "login step 2: code=%s captcha=%s 2fa=%s",
            payload.get("code"),
            bool(payload.get("captchaUrl")),
            bool(payload.get("notificationUrl")),
        )
        if not payload.get("ssecurity"):
            code = payload.get("code")
            if payload.get("captchaUrl"):
                self._remember_captcha(str(payload["captchaUrl"]))
                _LOGGER.warning(
                    "Xiaomi asks for a captcha for this account/IP (code %s). Log in once from the "
                    "Home Assistant network in a browser, then retry.",
                    code,
                )
                raise XiaomiCaptchaRequired(str(payload["captchaUrl"]))
            if url := payload.get("notificationUrl"):
                self.auth_url = url
                raise XiaomiTwoFactorRequired(url)
            description = str(
                payload.get("desc") or payload.get("description") or "login rejected by Xiaomi"
            )
            _LOGGER.warning("Xiaomi rejected the login: code=%s, description=%s", code, description)
            raise XiaomiAuthError(description, code=code if isinstance(code, int) else None,
                                  description=description)

        self._ssecurity = str(payload["ssecurity"])
        self._user_id = str(payload.get("userId"))
        self._c_user_id = str(payload.get("cUserId"))
        self._pass_token = payload.get("passToken")
        self._location = payload.get("location")
        if not self._location:
            raise XiaomiAuthError("login step 2 failed: no redirect location")

    async def _async_login_step_3(self) -> None:
        headers = {"User-Agent": self._agent}
        try:
            async with self._session.get(self._location or "", headers=headers, timeout=TIMEOUT) as response:
                await response.read()
                token = response.cookies.get("serviceToken")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"unable to obtain a service token: {err}") from err
        if not token:
            raise XiaomiAuthError(
                "Xiaomi did not return a serviceToken: the password or the passToken was rejected",
                description="no serviceToken",
            )
        self._service_token = token.value

    # -- API -------------------------------------------------------------

    async def async_fetch_captcha(self, url: str) -> bytes:
        """Download the captcha image Xiaomi asked for (same session/cookies)."""
        absolute = _absolute_auth_url(url)
        try:
            async with self._session.get(
                absolute, headers={"User-Agent": self._agent}, timeout=TIMEOUT
            ) as response:
                if response.status != 200:
                    raise XiaomiCloudError(f"captcha download failed with HTTP {response.status}")
                # the image response carries the ``ick`` cookie that identifies
                # this captcha instance - the answer must be posted with it
                self._capture_captcha_cookie(response.cookies)
                data = await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"unable to download the captcha: {err}") from err
        if not data:
            raise XiaomiCloudError("the captcha image is empty")
        return data

    async def async_get_devices(self, countries: list[str] | None = None) -> list[CloudDevice]:
        """Return all devices of the account, optionally limited to country hosts."""
        devices: list[CloudDevice] = []
        seen: set[str] = set()
        for country in countries or AVAILABLE_COUNTRIES:
            for device in await self._async_devices_for_country(country):
                if device.device_id in seen or not device.token:
                    continue
                seen.add(device.device_id)
                devices.append(device)
        return devices

    async def _async_devices_for_country(self, country: str) -> list[CloudDevice]:
        payload = await self._async_api_call(
            country,
            DEVICE_LIST_ENDPOINT,
            {"data": '{"getVirtualModel":false,"getHuamiDevices":0}'},
        )
        if not payload:
            return []
        result = payload.get("result") or {}
        raw_devices = result.get("list") or []
        if raw_devices:
            return [
                CloudDevice(
                    device_id=str(device.get("did")),
                    name=str(device.get("name") or device.get("model")),
                    model=str(device.get("model")),
                    token=str(device.get("token")),
                    country=country,
                    user_id=str(self._user_id) if self._user_id else None,
                )
                for device in raw_devices
            ]
        return await self._async_devices_from_homes(country)

    async def _async_devices_from_homes(self, country: str) -> list[CloudDevice]:
        """Fallback for accounts that only see their devices through homes."""
        payload = await self._async_api_call(
            country,
            HOMES_ENDPOINT,
            {
                "data": json.dumps(
                    {"fg": True, "fetch_share": True, "fetch_share_dev": True, "limit": 300, "app_ver": 7}
                )
            },
        )
        if not payload:
            return []
        result = payload.get("result") or {}
        homes = [
            CloudHome(int(home["id"]), int(home["uid"]))
            for home in (result.get("homelist") or []) + (result.get("share_home_list") or [])
            if home.get("id") and home.get("uid") is not None
        ]
        devices: list[CloudDevice] = []
        for home in homes:
            home_payload = await self._async_api_call(
                country,
                HOME_DEVICES_ENDPOINT,
                {
                    "data": json.dumps(
                        {
                            "home_id": home.home_id,
                            "home_owner": home.owner_id,
                            "limit": 200,
                            "get_split_device": True,
                            "support_smart_home": True,
                        }
                    )
                },
            )
            if not home_payload:
                continue
            for device in (home_payload.get("result") or {}).get("device_info") or []:
                devices.append(
                    CloudDevice(
                        device_id=str(device.get("did")),
                        name=str(device.get("name") or device.get("model")),
                        model=str(device.get("model")),
                        token=str(device.get("token")),
                        country=country,
                        home_id=home.home_id,
                        user_id=str(home.owner_id),
                    )
                )
        return devices

    async def async_get_map_url(self, device: CloudDevice, map_name: str) -> str | None:
        """Ask the cloud for a temporary download URL of a map object."""
        payload = await self._async_api_call(
            device.country,
            MAP_URL_ENDPOINT,
            {"data": json.dumps({"obj_name": map_name})},
        )
        url = ((payload or {}).get("result") or {}).get("url")
        if url:
            return str(url)
        # Some firmwares only expose the interim object storage endpoint.
        owner = device.user_id or self._user_id or ""
        payload = await self._async_api_call(
            device.country,
            MAP_URL_ENDPOINT_V2,
            {"data": json.dumps({"obj_name": f"{owner}/{device.device_id}/{map_name}"})},
        )
        url = ((payload or {}).get("result") or {}).get("url")
        return str(url) if url else None

    async def async_download(self, url: str) -> bytes:
        """Download the raw map blob."""
        try:
            async with self._session.get(url, timeout=DOWNLOAD_TIMEOUT) as response:
                if response.status != 200:
                    raise XiaomiApiError(f"map download failed with HTTP {response.status}")
                data = await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"unable to download the map: {err}") from err
        if not data:
            raise XiaomiApiError("the map download returned an empty body")
        return data

    async def _async_api_call(self, country: str, endpoint: str, params: dict[str, str]) -> dict[str, Any] | None:
        if not self.logged_in:
            raise XiaomiAuthError("not logged in")
        url = _api_url(country) + endpoint
        millis = round(time.time() * 1000)
        nonce = _generate_nonce(millis)
        signed_nonce = self._signed_nonce(nonce)
        fields = self._encrypt_params(url, "POST", signed_nonce, nonce, dict(params))

        headers = {
            "Accept-Encoding": "identity",
            "User-Agent": self._agent,
            "Content-Type": "application/x-www-form-urlencoded",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }
        cookies = {
            "userId": str(self._user_id),
            "yetAnotherServiceToken": str(self._service_token),
            "serviceToken": str(self._service_token),
            "locale": "en_GB",
            "timezone": "GMT+02:00",
            "is_daylight": "1",
            "dst_offset": "3600000",
            "channel": "MI_APP_STORE",
        }
        try:
            async with self._session.post(url, headers=headers, cookies=cookies, params=fields, timeout=TIMEOUT) as response:
                if response.status in (401, 403):
                    self._service_token = None
                    raise XiaomiAuthError(f"cloud rejected the request (HTTP {response.status})")
                if response.status != 200:
                    raise XiaomiApiError(f"cloud request failed with HTTP {response.status}")
                text = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"cloud request failed: {err}") from err

        decoded = _decrypt_rc4(self._signed_nonce(fields["_nonce"]), text)
        try:
            payload = json.loads(decoded)
        except ValueError as err:
            raise XiaomiApiError(f"unable to decode the cloud response: {err}") from err
        if isinstance(payload, dict) and payload.get("code") not in (0, None):
            message = payload.get("message") or payload.get("msg") or payload.get("code")
            if payload.get("code") in (2, 3, 4, 5):
                self._service_token = None
                raise XiaomiAuthError(str(message))
            raise XiaomiApiError(str(message))
        return payload if isinstance(payload, dict) else None

    # -- crypto helpers ---------------------------------------------------

    def _signed_nonce(self, nonce: str) -> str:
        digest = hashlib.sha256(base64.b64decode(self._ssecurity) + base64.b64decode(nonce))
        return base64.b64encode(digest.digest()).decode()

    def _encrypt_params(self, url: str, method: str, signed_nonce: str, nonce: str, params: dict[str, str]) -> dict[str, str]:
        params["rc4_hash__"] = _enc_signature(url, method, signed_nonce, params)
        for key, value in params.items():
            params[key] = _encrypt_rc4(signed_nonce, value)
        params.update(
            {
                "signature": _enc_signature(url, method, signed_nonce, params),
                "ssecurity": self._ssecurity or "",
                "_nonce": nonce,
            }
        )
        return params


# --------------------------------------------------------------------------
# Module level helpers (also covered by tests)
# --------------------------------------------------------------------------


def _absolute_auth_url(url: str) -> str:
    """Resolve a relative account.xiaomi.com link (captchas, 2FA) to a full URL."""
    return url if url.startswith("http") else f"https://account.xiaomi.com{url}"


def _api_url(country: str) -> str:
    return "https://" + ("" if country == "cn" else f"{country}.") + "api.io.mi.com/app"


def _to_json(text: str) -> Any:
    cleaned = text.replace("&&&START&&&", "")
    try:
        return json.loads(cleaned)
    except ValueError:
        return {}


def _generate_device_id() -> str:
    return "".join(chr(random.randint(97, 122)) for _ in range(6))


def _generate_agent() -> str:
    agent_id = "".join(chr(random.randint(65, 69)) for _ in range(13))
    suffix = "".join(chr(random.randint(97, 122)) for _ in range(18))
    return f"{suffix}-{agent_id} APP/com.xiaomi.mihome APPV/10.5.201"


def _generate_nonce(millis: int) -> str:
    raw = os.urandom(8) + int(millis / 60000).to_bytes(4, byteorder="big")
    return base64.b64encode(raw).decode()


def _enc_signature(url: str, method: str, signed_nonce: str, params: dict[str, str]) -> str:
    parts = [str(method).upper(), url.split("com")[1].replace("/app/", "/")]
    parts.extend(f"{key}={value}" for key, value in params.items())
    parts.append(signed_nonce)
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


def _encrypt_rc4(password: str, payload: str) -> str:
    cipher = ARC4.new(base64.b64decode(password))
    cipher.encrypt(bytes(1024))
    return base64.b64encode(cipher.encrypt(payload.encode())).decode()


def _decrypt_rc4(password: str, payload: str) -> str:
    cipher = ARC4.new(base64.b64decode(password))
    cipher.encrypt(bytes(1024))
    return cipher.encrypt(base64.b64decode(payload)).decode()


