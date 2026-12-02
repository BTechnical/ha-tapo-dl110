"""api.py against the fake lock: handshake, commands, jams and TLS policy.

The TLS test is the one that matters most: before this change every cloud
call, including the login that carries the account password, went out with
certificate checks off.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import unittest

import aiohttp

from _load import load
from fake_lock import FakeLock

api_mod = load("api")
logic = load("logic")


def make_api(lock: FakeLock):
    return api_mod.DlklapApi(
        ip="192.0.2.10",
        cloud_username="user@example.com",
        cloud_password="pw",
        lock_name="Front Door",
        websession=lock,
        logger=logging.getLogger("test"),
    )


class Api(unittest.TestCase):

    def test_reads_state_through_a_full_handshake(self) -> None:
        lock = FakeLock(lock_status=1, battery_percentage=55)
        info = asyncio.run(make_api(lock).get_device_info())
        self.assertEqual(info.lock_status, 1)
        self.assertEqual(info.battery_percentage, 55)
        self.assertEqual(info.raw["model"], "DL100")

    def test_lock_and_unlock_change_the_bolt(self) -> None:
        lock = FakeLock(lock_status=0)
        api = make_api(lock)

        async def run() -> None:
            await api.set_lock(False)
            self.assertEqual(lock.lock_status, 1)
            await api.set_lock(True)
            self.assertEqual(lock.lock_status, 0)

        asyncio.run(run())

    def test_jam_reported_by_the_lock_reads_as_jammed(self) -> None:
        for code in (3, 4):
            info = asyncio.run(make_api(FakeLock(lock_status=code)).get_device_info())
            self.assertTrue(logic.is_jammed(info.lock_status))
            self.assertIsNone(logic.is_locked(info.lock_status))

    def test_a_command_that_jams_fails_instead_of_reporting_success(self) -> None:
        lock = FakeLock(lock_status=1, command_result=4)
        with self.assertRaises(api_mod.DlklapError):
            asyncio.run(make_api(lock).set_lock(True))
        self.assertEqual(lock.lock_status, 4)


class SleepingLock(unittest.TestCase):

    def setUp(self) -> None:
        self._delays = api_mod.LOCK_WAKE_RETRY_DELAYS
        api_mod.LOCK_WAKE_RETRY_DELAYS = (0, 0)

    def tearDown(self) -> None:
        api_mod.LOCK_WAKE_RETRY_DELAYS = self._delays

    def test_a_lock_that_wakes_on_the_third_try_connects_in_one_session_attempt(self) -> None:
        lock = FakeLock(wake_failures=2)
        info = asyncio.run(make_api(lock).get_device_info())
        self.assertEqual(info.lock_status, 0)
        self.assertEqual(lock.count("/app/handshake0"), 3)
        # No extra cloud logins were made to get there.
        self.assertEqual(lock.count("wap.tplinkcloud.com"), 2)  # login + device list

    def test_a_lock_that_never_answers_still_fails_clearly(self) -> None:
        lock = FakeLock(wake_failures=1000)
        with self.assertRaises(api_mod.DlklapError) as ctx:
            asyncio.run(make_api(lock).get_device_info())
        self.assertIn("Network error contacting", str(ctx.exception))
        self.assertEqual(lock.count("wap.tplinkcloud.com"), 2)  # login + device list, once

    def test_cloud_failures_are_not_retried_this_way(self) -> None:
        lock = FakeLock(raise_on_post=aiohttp.ClientConnectionError("down"))
        with self.assertRaises(api_mod.DlklapError):
            asyncio.run(make_api(lock).get_device_info())
        # Two session attempts, one cloud call each: no wake retries on the cloud.
        self.assertEqual(lock.count("wap.tplinkcloud.com"), 2)


class Redirects(unittest.TestCase):

    def test_no_request_follows_redirects(self) -> None:
        lock = FakeLock()
        asyncio.run(make_api(lock).get_device_info())
        self.assertTrue(lock.calls)
        self.assertEqual({c.allow_redirects for c in lock.calls}, {False})

    def test_a_redirect_is_an_error_not_followed(self) -> None:
        lock = FakeLock(login_http_status=302)
        with self.assertRaises(api_mod.DlklapError) as ctx:
            asyncio.run(make_api(lock).get_device_info())
        self.assertNotIsInstance(ctx.exception, api_mod.DlklapAuthError)
        self.assertNotIn("evil.example", str(ctx.exception))


class ErrorCodes(unittest.TestCase):

    def test_only_real_numbers_are_reported(self) -> None:
        code = api_mod._error_code
        self.assertEqual(code({"error_code": -20601}), -20601)
        self.assertEqual(code({"error_code": "-20601"}), -20601)
        self.assertEqual(code({"code": 10000}), 10000)
        self.assertEqual(code({"error_code": 0, "code": 5}), 5)

    def test_text_objects_and_oversized_values_become_unknown(self) -> None:
        code = api_mod._error_code
        for bad in (
            {"error_code": "token=SECRET123"},
            {"error_code": "12 token=SECRET"},
            {"error_code": {"token": "SECRET123"}},
            {"error_code": ["SECRET123"]},
            {"error_code": True},
            {"error_code": 10**12},
            {"error_code": "9" * 40},
            {"error_code": None},
            {},
            "SECRET123",
            None,
        ):
            self.assertEqual(code(bad), "unknown", msg=repr(bad))

    def test_a_hostile_code_never_reaches_the_error_text(self) -> None:
        lock = FakeLock(login_error_code="token=SECRET123")
        with self.assertRaises(api_mod.DlklapAuthError) as ctx:
            asyncio.run(make_api(lock).get_device_info())
        self.assertNotIn("SECRET123", str(ctx.exception))
        self.assertIn("unknown", str(ctx.exception))


class LockDiscoveryPrivacy(unittest.TestCase):

    def run_mismatch(self, lock: FakeLock):
        api = api_mod.DlklapApi(
            ip="192.0.2.10", cloud_username="user@example.com", cloud_password="pw",
            lock_name="Garage", websession=lock, logger=logging.getLogger("disc"),
        )
        with self.assertLogs("disc", level="DEBUG") as logs:
            with self.assertRaises(api_mod.DlklapError) as ctx:
                asyncio.run(api.get_device_info())
        return ctx.exception, logs, api

    def test_lock_names_stay_out_of_the_error_and_the_attribute(self) -> None:
        lock = FakeLock(aliases=("Front Door", "Back Door"))
        err, logs, api = self.run_mismatch(lock)
        visible = [str(err), api.last_connect_error or ""] + [
            r.getMessage() for r in logs.records if r.levelno >= logging.INFO
        ]
        for text in visible:
            self.assertNotIn("Front Door", text)
            self.assertNotIn("Back Door", text)
        self.assertIn("2", str(err))

    def test_names_are_listed_only_at_debug_level(self) -> None:
        lock = FakeLock(aliases=("Front Door", "Back Door"))
        _, logs, _ = self.run_mismatch(lock)
        debug = [r.getMessage() for r in logs.records if r.levelno == logging.DEBUG]
        self.assertTrue(any("Front Door" in m and "Back Door" in m for m in debug))

    def test_no_discovery_log_carries_raw_aliases_or_the_configured_name(self) -> None:
        lock = FakeLock(aliases=("Front Door", "Back Door"))
        _, logs, _ = self.run_mismatch(lock)
        for record in logs.records:
            if record.levelno >= logging.INFO:
                self.assertNotIn("Garage", record.getMessage())


class BadCredentials(unittest.TestCase):

    def test_a_rejected_login_is_not_retried_and_stays_an_auth_error(self) -> None:
        lock = FakeLock(login_error_code=-20601)
        with self.assertRaises(api_mod.DlklapAuthError):
            asyncio.run(make_api(lock).get_device_info())
        # One login attempt per poll, so a wrong password cannot hammer the
        # TP-Link account into a lockout.
        self.assertEqual(lock.count("wap.tplinkcloud.com"), 1)
        self.assertEqual(lock.count("/app/"), 0)

    def test_a_network_failure_is_not_an_auth_error(self) -> None:
        lock = FakeLock(raise_on_post=aiohttp.ClientConnectionError("down"))
        with self.assertRaises(api_mod.DlklapError) as ctx:
            asyncio.run(make_api(lock).get_device_info())
        self.assertNotIsInstance(ctx.exception, api_mod.DlklapAuthError)


class ResponseIntegrity(unittest.TestCase):

    def test_a_tampered_reply_is_rejected_not_believed(self) -> None:
        lock = FakeLock(lock_status=1, tamper_response=True)
        with self.assertRaises(api_mod.DlklapError) as ctx:
            asyncio.run(make_api(lock).get_device_info())
        self.assertIn("Response integrity check failed", str(ctx.exception.__cause__ or ctx.exception))

    def test_a_server_proof_that_does_not_match_is_rejected(self) -> None:
        lock = FakeLock(bad_server_proof=True)
        with self.assertRaises(api_mod.DlklapError):
            asyncio.run(make_api(lock).get_device_info())
        self.assertEqual(lock.count("/app/handshake2"), 0)

    def test_padding_is_validated(self) -> None:
        unpad = api_mod._pkcs7_unpad
        self.assertEqual(unpad(b"abc" + b"\x0d" * 13), b"abc")
        for bad in (b"", b"x" * 15, b"x" * 15 + b"\x00", b"x" * 15 + b"\x11", b"x" * 14 + b"\x01\x02"):
            with self.assertRaises(api_mod.DlklapError, msg=bad):
                unpad(bad)


class ProbeService(unittest.TestCase):
    """probe_methods may only send read-only methods to the lock."""

    def test_methods_that_operate_the_lock_or_list_users_are_refused(self) -> None:
        for method in ("setLockStatus", "getUserList", "setDeviceInfo", "factoryReset"):
            lock = FakeLock(lock_status=0)
            with self.assertRaises(api_mod.DlklapError, msg=method):
                asyncio.run(make_api(lock).call_methods([method]))
            self.assertEqual(lock.lock_status, 0)
            # Refused before any network traffic, not just before the lock acts.
            self.assertEqual(lock.calls, [])

    def test_one_bad_method_refuses_the_whole_batch(self) -> None:
        lock = FakeLock()
        with self.assertRaises(api_mod.DlklapError):
            asyncio.run(make_api(lock).call_methods(["getComponentList", "setLockStatus"]))
        self.assertEqual(lock.calls, [])

    def test_read_only_methods_still_work(self) -> None:
        lock = FakeLock()
        out = asyncio.run(make_api(lock).call_methods(["getDeviceInfo", "getEventLog"]))
        self.assertEqual(out["getDeviceInfo"]["error_code"], 0)
        self.assertIn("getEventLog", out)


class ErrorHygiene(unittest.TestCase):
    """Errors reach logs and entity attributes, so they must not carry secrets."""

    def test_a_cloud_login_failure_shows_only_the_error_code(self) -> None:
        lock = FakeLock(login_error_code=-20601)
        api = make_api(lock)
        with self.assertRaises(api_mod.DlklapAuthError) as ctx:
            asyncio.run(api.get_device_info())
        self.assertIn("-20601", str(ctx.exception))
        self.assertNotIn("LEAKED-TOKEN", str(ctx.exception))
        self.assertNotIn("LEAKED-TOKEN", api.last_connect_error or "")

    def test_network_errors_do_not_echo_the_request_url(self) -> None:
        url = "https://wap.tplinkcloud.com/?token=SECRETTOKEN"
        lock = FakeLock(raise_on_post=aiohttp.ClientConnectionError(url))
        api = make_api(lock)
        with self.assertRaises(api_mod.DlklapError) as ctx:
            asyncio.run(api.get_device_info())
        self.assertNotIn("SECRETTOKEN", str(ctx.exception))
        self.assertNotIn("SECRETTOKEN", api.last_connect_error or "")
        self.assertIn("wap.tplinkcloud.com", str(ctx.exception))

    def test_a_tls_failure_is_reported_as_one_without_details(self) -> None:
        lock = FakeLock(raise_on_post=aiohttp.ClientSSLError(None, ssl.SSLError("bad cert")))
        api = make_api(lock)
        with self.assertRaises(api_mod.DlklapError) as ctx:
            asyncio.run(api.get_device_info())
        self.assertIn("TLS verification failed", str(ctx.exception))


class TlsPolicy(unittest.TestCase):

    def test_no_cloud_call_ever_disables_certificate_checks(self) -> None:
        lock = FakeLock()
        asyncio.run(make_api(lock).get_device_info())
        # "default" means api.py passed no ssl argument, so aiohttp verifies.
        self.assertEqual(set(lock.ssl_for("wap.tplinkcloud.com")), {"default"})
        self.assertEqual(set(lock.ssl_for("/control-key")), {"default"})
        self.assertNotIn(False, [c.ssl for c in lock.calls])

    def test_control_key_call_uses_the_pinned_context_when_given(self) -> None:
        lock = FakeLock()
        ctx = api_mod.build_control_key_ssl_context()
        api = api_mod.DlklapApi(
            ip="192.0.2.10",
            cloud_username="user@example.com",
            cloud_password="pw",
            lock_name="Front Door",
            websession=lock,
            logger=logging.getLogger("test"),
            control_key_ssl=ctx,
        )
        asyncio.run(api.get_device_info())
        self.assertEqual(lock.ssl_for("/control-key"), [ctx])
        self.assertEqual(set(lock.ssl_for("wap.tplinkcloud.com")), {"default"})

    def test_pinned_context_verifies_and_trusts_only_the_tplink_root(self) -> None:
        ctx = api_mod.build_control_key_ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        roots = ctx.get_ca_certs()
        self.assertEqual(len(roots), 1)
        self.assertIn((("commonName", "tp-link-CA"),), roots[0]["subject"])

    def test_a_swapped_ca_file_is_refused(self) -> None:
        original = api_mod.TPLINK_CA_SHA256
        api_mod.TPLINK_CA_SHA256 = "00" * 32
        try:
            with self.assertRaises(api_mod.DlklapError):
                api_mod.build_control_key_ssl_context()
        finally:
            api_mod.TPLINK_CA_SHA256 = original


if __name__ == "__main__":
    unittest.main()
