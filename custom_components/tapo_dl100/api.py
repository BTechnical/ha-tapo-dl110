"""DLKLAP client for Tapo DL-series locks."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any
from uuid import uuid4

import aiohttp
from Crypto.Cipher import AES


Json = dict[str, Any]

# Root of TP-Link's private CA ("tp-link-CA", valid 2018-2068). The
# control-key host (*.tplinknbu.com) chains to it and public roots do not
# trust it, so it is pinned here instead of turning verification off.
# SHA-256 fingerprint of the certificate in tplink_ca.pem:
TPLINK_CA_SHA256 = (
    "8B:54:F0:36:4E:84:0F:B0:10:D5:17:32:47:25:F0:D3:02:45:D3:5B:45:F9:BE:4B:6E:50:B8:4F:03:FD:EC:19"
)
TPLINK_CA_FILE = Path(__file__).with_name("tplink_ca.pem")


def build_control_key_ssl_context() -> ssl.SSLContext:
    """Return a TLS context that trusts only TP-Link's private root.

    Reads a file, so call it from an executor inside Home Assistant.
    """
    pem = TPLINK_CA_FILE.read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
    fingerprint = hashlib.sha256(der).hexdigest().upper()
    expected = TPLINK_CA_SHA256.replace(":", "")
    if fingerprint != expected:
        raise DlklapError("Bundled TP-Link CA certificate does not match its pinned fingerprint")
    return ssl.create_default_context(cadata=pem)


class DlklapError(Exception):
    """Base error class."""


class DlklapAuthError(DlklapError):
    """The TP-Link account rejected the login (wrong or changed credentials)."""


class DlklapTokenError(DlklapError):
    """The session token or control key was refused; log in again."""


class DlklapConnectionError(DlklapError):
    """A request failed on the network. `kind` is "ssl", "timeout" or "network".

    Messages carry only the exception class and host. aiohttp's own messages
    can include the full request URL, and the cloud getDeviceList URL carries
    the session token, so they are never passed on.
    """

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)

# The lock sleeps its Wi-Fi radio between uses, and the first request after a
# sleep can fail while it wakes. Retry that first contact a couple of times
# with a growing pause before giving up. Only the local handshake0 call does
# this; cloud calls are never repeated this way, so a wrong password cannot
# turn into a burst of logins.
LOCK_WAKE_RETRY_DELAYS = (1.5, 3.0)
# Module level: _post has a parameter named `ssl` that shadows the module.
_SSL_ERRORS = (aiohttp.ClientSSLError, ssl.SSLError)


_NUMERIC_CODE = re.compile(r"-?\d{1,9}")


def _error_code(payload: Any) -> int | str:
    """Return the numeric error code of a cloud reply, or "unknown".

    Only a real integer (or a string of digits) of sane size is accepted. A
    reply that puts text or an object in the code field must not be able to
    smuggle its content into an exception message, a log line or an entity
    attribute.
    """
    if isinstance(payload, dict):
        for key in ("error_code", "code"):
            value = payload.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and value != 0 and abs(value) < 10**9:
                return value
            if isinstance(value, str) and _NUMERIC_CODE.fullmatch(value.strip()):
                number = int(value.strip())
                if number != 0:
                    return number
    return "unknown"


def _parse_json(raw: bytes, what: str) -> Json:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DlklapError(f"{what}: response was not valid JSON") from None
    if not isinstance(payload, dict):
        raise DlklapError(f"{what}: unexpected response shape")
    return payload


def match_lock(dl_locks: list[Json], lock_name: str) -> Json | None:
    """Pick the configured lock from the account's DL-series devices.

    Matches the decoded alias (case-insensitive), the raw alias or the
    deviceId. An account with exactly one DL lock matches it regardless of
    the name. Returns None when nothing matches.
    """
    target = lock_name.strip()
    for d in dl_locks:
        raw_alias = str(d.get("alias") or "").strip()
        decoded = _decode_alias(raw_alias)
        dev_id = str(d.get("deviceId") or "").strip()
        if (
            target.lower() == decoded.lower()
            or target == raw_alias
            or target == dev_id
        ):
            return d
    if len(dl_locks) == 1:
        return dl_locks[0]
    return None


def _decode_alias(raw_alias: str | None) -> str:
    """Decode base64 device alias returned by TP-Link Cloud API."""
    if not raw_alias:
        return ""
    try:
        decoded_bytes = base64.b64decode(raw_alias.strip(), validate=True)
        return decoded_bytes.decode("utf-8").strip()
    except Exception:
        return raw_alias.strip()


def _sha(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for part in parts:
        h.update(part)
    return h.digest()


def _pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    """Strip PKCS#7 padding, rejecting anything malformed."""
    if not data or len(data) % 16:
        raise DlklapError("Malformed response from lock (bad length)")
    pad = data[-1]
    if not 1 <= pad <= 16 or data[-pad:] != bytes([pad]) * pad:
        raise DlklapError("Malformed response from lock (bad padding)")
    return data[:-pad]


def _aes_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).encrypt(data)


def _aes_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).decrypt(data)


def _extract_json(data: bytes) -> Json:
    text = data.decode("utf-8")
    start = text.find("{")
    if start < 0:
        raise DlklapError("No JSON object start in response")
    depth = 0
    in_str = False
    esc = False
    for idx in range(start, len(text)):
        char = text[idx]
        if in_str:
            if esc:
                esc = False
            elif char == "\\":
                esc = True
            elif char == '"':
                in_str = False
        elif char == '"':
            in_str = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : idx + 1])
    raise DlklapError("No complete JSON object in response")


# Read-only methods the probe_methods service may send to the lock. Anything
# else is refused, so the service cannot be used to operate the lock or to
# read the user list. Keep this to "get..." methods that return no secrets.
PROBE_ALLOWED_METHODS = (
    "getDeviceInfo",
    "getComponentList",
    "getDeviceRunningInfo",
    "getLockStatus",
    "getEventLog",
    "getLockLog",
    "getLogList",
    "getDoorLockLog",
    "getHistoryLog",
    "getRecordList",
    "getLockRecord",
    "getUnlockRecord",
    "getEventList",
)


@dataclass
class DeviceInfo:
    """DL-series device state."""

    lock_status: int
    battery_percentage: int | None
    at_low_battery: bool | None
    raw: Json


class _Session:
    """A live DLKLAP session."""

    def __init__(
        self,
        ip: str,
        lsk: bytes,
        ldk: bytes,
        ivb: bytes,
        seq: int,
        cookie: str,
        websession: aiohttp.ClientSession,
    ) -> None:
        self._ip = ip
        self._lsk = lsk
        self._ldk = ldk
        self._ivb = ivb
        self._seq = seq
        self._cookie = cookie
        self._websession = websession

    async def call(self, requests: list[Json]) -> Json:
        return await self._request({"method": "multipleRequest", "params": {"requests": requests}})

    async def _request(self, plaintext: Json) -> Json:
        self._seq += 1
        seqb = self._seq.to_bytes(4, "big", signed=False)
        iv = self._ivb + seqb
        payload = json.dumps(plaintext).encode("utf-8")
        ciphertext = _aes_encrypt(self._lsk, iv, _pkcs7_pad(payload))
        mac = _sha(self._ldk, seqb, ciphertext)
        body = mac + ciphertext

        status, _, raw = await _post(
            self._websession,
            f"http://{self._ip}:80/app/request?seq={self._seq}",
            headers={
                "Referer": f"http://{self._ip}:80/",
                "Accept": "application/json",
                "requestByApp": "true",
                "Content-Type": "text/plain",
                "Cookie": self._cookie,
            },
            body=body,
        )
        if status != 200:
            raise DlklapError(f"/app/request HTTP {status} (seq={self._seq})")
        # The lock authenticates its replies with the same MAC form as requests
        # (PROTOCOL.md 4.7). Check it before decrypting, so a reply altered on
        # the (plain HTTP) LAN, for example to fake "locked", is rejected.
        if len(raw) < 48 or (len(raw) - 32) % 16:
            raise DlklapError("Malformed response from lock (bad length)")
        expected = _sha(self._ldk, seqb, raw[32:])
        if not hmac.compare_digest(raw[:32], expected):
            raise DlklapError("Response integrity check failed (bad MAC)")
        decrypted = _pkcs7_unpad(_aes_decrypt(self._lsk, iv, raw[32:]))
        return _extract_json(decrypted)


async def _post(
    websession: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    body: bytes | str,
    ssl: ssl.SSLContext | None = None,
) -> tuple[int, aiohttp.typedefs.LooseHeaders, bytes]:
    # Never follow redirects: a redirect could carry the cookie or token
    # headers to another host. A 3xx simply fails as an unexpected status.
    kwargs: dict[str, Any] = {
        "headers": headers,
        "data": body,
        "timeout": REQUEST_TIMEOUT,
        "allow_redirects": False,
    }
    if ssl is not None:
        kwargs["ssl"] = ssl
    host = urlsplit(url).hostname or "host"
    try:
        async with websession.post(url, **kwargs) as response:
            return response.status, response.headers, await response.read()
    except asyncio.TimeoutError:
        raise DlklapConnectionError(f"Timed out contacting {host}", "timeout") from None
    except _SSL_ERRORS as err:
        raise DlklapConnectionError(
            f"TLS verification failed for {host} ({type(err).__name__})", "ssl"
        ) from None
    except aiohttp.ClientError as err:
        raise DlklapConnectionError(
            f"Network error contacting {host} ({type(err).__name__})", "network"
        ) from None


class DlklapApi:
    """Async client for TP-Link DLKLAP endpoints used by DL-series locks."""

    def __init__(
        self,
        ip: str,
        cloud_username: str,
        cloud_password: str,
        lock_name: str,
        websession: aiohttp.ClientSession,
        logger: logging.Logger,
        terminal_uuid: str | None = None,
        device_id: str | None = None,
        control_key_ssl: ssl.SSLContext | None = None,
    ) -> None:
        self.ip = ip
        self.cloud_username = cloud_username
        self.cloud_password = cloud_password
        self.lock_name = lock_name
        # TLS is verified on every cloud call. wap.tplinkcloud.com uses a
        # public certificate. The control-key host presents a certificate
        # from TP-Link's private CA (PROTOCOL.md section 11), so Home
        # Assistant passes a context from build_control_key_ssl_context()
        # that trusts only that pinned root. With no context given, the
        # default (verifying) behaviour applies: certificate checks are
        # never switched off.
        self.control_key_ssl = control_key_ssl
        self.websession = websession
        self.log = logger

        self.terminal_uuid = terminal_uuid
        self.device_id = device_id
        self._token: str | None = None
        self._account_id: str | None = None
        self._session: _Session | None = None
        self._lock = asyncio.Lock()
        self.last_connect_error: str | None = None
        self.last_success_at: str | None = None

    def _hint_for_error(self, err: Exception) -> str:
        """Return an actionable hint for known connection/auth/TLS failures."""
        if isinstance(err, DlklapAuthError):
            return (
                "Authentication failed. Verify the TP-Link cloud username and "
                "password in the integration."
            )
        if isinstance(err, DlklapConnectionError):
            if err.kind == "ssl":
                return (
                    "TLS verification failed. Check outbound network filtering and "
                    "TLS interception; certificate checks are never disabled."
                )
            return (
                "Network request failed. Check internet/local connectivity, the "
                "lock IP address, and whether the lock is reachable."
            )
        if isinstance(err, DlklapTokenError):
            return "The cloud session was refused; the integration will log in again."
        return (
            "Unexpected service failure. Enable debug logs for this integration "
            "and check the Home Assistant logs."
        )

    async def get_device_info(self) -> DeviceInfo:
        async def _do_call(session: _Session) -> DeviceInfo:
            result = await session.call([{"method": "getDeviceInfo"}])
            info = result["result"]["responses"][0]["result"]
            return DeviceInfo(
                lock_status=info["lock_status"],
                battery_percentage=info.get("battery_percentage"),
                at_low_battery=info.get("at_low_battery"),
                raw=info,
            )

        return await self._with_session(_do_call)

    async def set_lock(self, locked: bool) -> None:
        async def _do_call(session: _Session) -> None:
            target_status = 0 if locked else 1
            response = await session.call(
                [
                    {
                        "method": "setLockStatus",
                        "params": {
                            "lock_status": target_status,
                            "sa_user_id": "local_1",
                        },
                    }
                ]
            )
            resp = response.get("result", {}).get("responses", [{}])[0]
            if resp.get("error_code") != 0:
                raise DlklapError(f"setLockStatus failed (error_code={_error_code(resp)})")

            # Some battery-saving states can acknowledge the command before
            # the lock actually applies it. Verify final status explicitly.
            for _ in range(3):
                verify = await session.call([{"method": "getDeviceInfo"}])
                info = verify["result"]["responses"][0]["result"]
                if info.get("lock_status") == target_status:
                    return
                await asyncio.sleep(0.5)

            raise DlklapError(
                f"Lock state verification failed: expected {target_status}, "
                f"got {info.get('lock_status')}"
            )

        await self._with_session(_do_call)

    async def call_methods(self, methods: list[str], batch_size: int = 4) -> dict[str, Json]:
        """Call read-only methods and return each raw response, including errors."""
        refused = [m for m in methods if m not in PROBE_ALLOWED_METHODS]
        if refused:
            raise DlklapError(f"Method not allowed: {', '.join(map(str, refused))}")

        async def _do_call(session: _Session) -> dict[str, Json]:
            results: dict[str, Json] = {}
            for start in range(0, len(methods), batch_size):
                batch = methods[start : start + batch_size]
                response = await session.call([{"method": m} for m in batch])
                responses = response.get("result", {}).get("responses")
                if not isinstance(responses, list):
                    for method in batch:
                        results[method] = {"batch_response": response}
                    continue
                for method, resp in zip(batch, responses):
                    results[method] = resp
                for method in batch[len(responses) :]:
                    results[method] = {"error": "no response returned"}
            return results

        return await self._with_session(_do_call)

    async def _with_session(self, fn):
        async with self._lock:
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    await self._ensure_identifiers()
                    if self._session is None:
                        self._session = await self._handshake()
                        self.log.debug("New DLKLAP session established.")
                    result = await fn(self._session)
                    self.last_connect_error = None
                    self.last_success_at = (
                        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    )
                    return result
                except DlklapAuthError as err:
                    # Wrong credentials will not fix themselves, and retrying
                    # a failed login risks locking the TP-Link account.
                    self._session = None
                    self._token = None
                    self.last_connect_error = str(err)
                    self.log.error("Tapo DL100: %s", self._hint_for_error(err))
                    raise
                except Exception as err:  # noqa: BLE001
                    last_err = err
                    self.last_connect_error = str(err)
                    self.log.warning("Session attempt %s failed: %s", attempt + 1, err)
                    self.log.error("Tapo DL100 connection hint: %s", self._hint_for_error(err))

                    self._session = None
                    if isinstance(err, DlklapTokenError):
                        self._token = None
                    await asyncio.sleep(0.5)
            raise DlklapError(f"Session retries exhausted: {last_err}") from last_err

    async def _ensure_identifiers(self) -> None:
        if not self.terminal_uuid:
            self.terminal_uuid = str(uuid4()).upper()
            self.log.debug("Generated a new terminal id.")
        if self.device_id:
            return

        await self._ensure_token()
        status, _, raw = await _post(
            self.websession,
            f"https://wap.tplinkcloud.com/?token={self._token}",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"method": "getDeviceList"}),
        )
        if status != 200:
            raise DlklapError(f"getDeviceList HTTP {status}")
        payload = _parse_json(raw, "getDeviceList")
        if payload.get("error_code") != 0:
            raise DlklapError(f"getDeviceList failed (error_code={_error_code(payload)})")
        devices = payload.get("result", {}).get("deviceList", [])
        dl_locks = [
            d
            for d in devices
            if str(d.get("deviceModel", "")).upper().startswith("DL")
        ]
        self.log.debug("DL device discovery: found %s DL-series device(s).", len(dl_locks))
        if not dl_locks:
            self.log.error(
                "No DL-series devices found on account after successful login. "
                "Verify this TP-Link account owns at least one DL lock in the Tapo app."
            )
            raise DlklapError("No DL-series lock devices found on this TP-Link account")

        match = match_lock(dl_locks, self.lock_name)
        if not match:
            # Lock names are the user's own data and can end up in public bug
            # reports, so the always-on error and the exception (which becomes
            # an entity attribute) carry only a count. The names are listed at
            # debug level, where the user asked for detail.
            self.log.error(
                "None of the %s DL-series locks on this account matches the "
                "configured name. Set the name to match the Tapo app name exactly "
                "(enable debug logging for this integration to list the names).",
                len(dl_locks),
            )
            self.log.debug(
                "Available lock names: %s",
                [_decode_alias(d.get("alias")) for d in dl_locks],
            )
            raise DlklapError(
                f"No DL-series lock matches the configured name ({len(dl_locks)} on this account)"
            )
        self.device_id = match["deviceId"]

    async def _ensure_token(self) -> None:
        if self._token:
            return
        if not self.terminal_uuid:
            self.terminal_uuid = str(uuid4()).upper()
        body = {
            "method": "login",
            "params": {
                "appType": "Tapo_Android",
                "cloudUserName": self.cloud_username,
                "cloudPassword": self.cloud_password,
                "terminalUUID": self.terminal_uuid,
                "refreshTokenNeeded": False,
            },
        }
        status, _, raw = await _post(
            self.websession,
            "https://wap.tplinkcloud.com/",
            headers={"Content-Type": "application/json"},
            body=json.dumps(body),
        )
        if status in (401, 403):
            raise DlklapAuthError(f"login rejected (HTTP {status})")
        if status != 200:
            raise DlklapError(f"login HTTP {status}")
        payload = _parse_json(raw, "login")
        if payload.get("error_code") != 0:
            raise DlklapAuthError(f"login failed (error_code={_error_code(payload)})")
        try:
            self._token = payload["result"]["token"]
            self._account_id = str(payload["result"]["accountId"])
        except (KeyError, TypeError):
            raise DlklapError("login: response is missing the token") from None
        self.log.debug("TP-Link cloud login succeeded.")

    async def _post_to_lock_with_wake(
        self, url: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, aiohttp.typedefs.LooseHeaders, bytes]:
        """First contact with the lock, tolerating a lock that is still waking."""
        for delay in (*LOCK_WAKE_RETRY_DELAYS, None):
            try:
                return await _post(self.websession, url, headers=headers, body=body)
            except DlklapConnectionError as err:
                if delay is None:
                    raise
                self.log.debug(
                    "Lock did not answer (%s); it may be waking up. Retrying in %.1fs",
                    err.kind,
                    delay,
                )
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _handshake(self) -> _Session:
        if not self._account_id:
            await self._ensure_token()
        base = f"http://{self.ip}:80"
        local_headers = {"Content-Type": "text/plain", "Referer": f"{base}/"}

        random4 = b""
        control_key = None
        await self._ensure_token()
        for attempt in range(2):
            random4 = os.urandom(4)
            digest = _sha((random4.hex() + self._account_id).upper().encode("ascii"))
            hs0_body = digest[:32] + b"\x00"
            hs0_status, _, hs0_raw = await self._post_to_lock_with_wake(
                f"{base}/app/handshake0",
                headers=local_headers,
                body=hs0_body,
            )
            if hs0_status != 200:
                raise DlklapError(f"handshake0 HTTP {hs0_status}")
            secret = hs0_raw.decode("utf-8").strip()

            ck_status, _, ck_raw = await _post(
                self.websession,
                f"https://use1-app-server.iot.i.tplinknbu.com/v1/things/{self.device_id}/control-key",
                headers={
                    "Authorization": f"ut|{self._token}",
                    "app-cid": f"app:Tapo_Android:{self.terminal_uuid}",
                    "App-Type": "Tapo_Android",
                    "x-app-name": "Tapo_Android",
                    "UUID": self.terminal_uuid,
                    "Terminal-Id": self.terminal_uuid,
                    "x-term-id": self.terminal_uuid,
                    "Platform": "ANDROID",
                    "X-App-Os": "android",
                    "Content-Type": "application/json",
                },
                body=json.dumps(
                    {"secret": secret, "random": random4.hex().upper()}
                ),
                ssl=self.control_key_ssl,
            )
            if ck_status != 200:
                raise DlklapTokenError(f"control-key HTTP {ck_status}")
            ck_payload = _parse_json(ck_raw, "control-key")
            ck_result = ck_payload.get("result")
            try:
                ck_code = int(
                    ck_payload.get("code")
                    or ck_payload.get("error_code")
                    or (ck_result.get("code") if isinstance(ck_result, dict) else 0)
                    or 0
                )
            except (TypeError, ValueError):
                ck_code = 0
            ck_obj = ck_result or ck_payload.get("data") or ck_payload
            if not isinstance(ck_obj, dict):
                ck_obj = {}
            control_key = ck_obj.get("controlKey") or ck_obj.get("control_key")
            if control_key:
                break
            if ck_code == 10000 and attempt == 0:
                self._token = None
                await self._ensure_token()
                continue
            raise DlklapTokenError(
                f"control-key missing (code={_error_code({'code': ck_code}) if ck_code else _error_code(ck_payload)})"
            )

        if not control_key:
            raise DlklapTokenError("control-key retry exhausted")

        control_key_bytes = control_key.upper().encode("ascii")
        lmk = _sha(control_key_bytes)
        local_random = os.urandom(16)
        hs1_body = local_random + _sha(local_random + control_key_bytes)
        hs1_status, hs1_headers, hs1_raw = await _post(
            self.websession,
            f"{base}/app/handshake1",
            headers=local_headers,
            body=hs1_body,
        )
        if hs1_status != 200:
            raise DlklapError(f"handshake1 HTTP {hs1_status}")

        cookie_token = ""
        for cookie_line in hs1_headers.getall("Set-Cookie", []):
            for part in cookie_line.split(";"):
                token = part.strip()
                if token.startswith("TP_SESSIONID="):
                    cookie_token = token
                    break
            if cookie_token:
                break
        if not cookie_token:
            raise DlklapError("No TP_SESSIONID cookie on handshake1")

        if len(hs1_raw) < 48:
            raise DlklapError("handshake1 response too short")
        remote_random = hs1_raw[:16]
        server_proof = hs1_raw[16:48]
        expected_proof = _sha(local_random + remote_random + lmk)
        if not hmac.compare_digest(expected_proof, server_proof):
            raise DlklapError("handshake1 server proof mismatch")

        hs2_status, _, _ = await _post(
            self.websession,
            f"{base}/app/handshake2",
            headers={**local_headers, "Cookie": cookie_token},
            body=_sha(remote_random + local_random + lmk),
        )
        if hs2_status != 200:
            raise DlklapError(f"handshake2 HTTP {hs2_status}")

        def kdf(tag: str) -> bytes:
            return _sha(tag.encode("ascii") + local_random + remote_random + lmk)

        lsk = kdf("lsk")[:16]
        ldk = kdf("ldk")[:28]
        iv_full = kdf("iv")
        ivb = iv_full[:12]
        seq0 = int.from_bytes(iv_full[28:32], "big") & 0x7FFFFFFF

        return _Session(
            ip=self.ip,
            lsk=lsk,
            ldk=ldk,
            ivb=ivb,
            seq=seq0,
            cookie=cookie_token,
            websession=self.websession,
        )
