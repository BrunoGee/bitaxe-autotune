"""Tests for the AxeOS settings route: PATCH /api/system only (2.0.1)."""

import io
import json
import unittest
import urllib.error
from unittest import mock

from bitaxe_autotune.api import AxeOSClient, SETTINGS_PATH


def _ok(body="{}"):
    """Context manager faking a successful HTTP response."""
    resp = mock.Mock()
    resp.read = mock.Mock(return_value=body.encode())
    ctx = mock.Mock()
    ctx.__enter__ = mock.Mock(return_value=resp)
    ctx.__exit__ = mock.Mock(return_value=False)
    return ctx


def _http_error(code, body=""):
    """HTTPError with a readable body, like the real firmware errors."""
    return urllib.error.HTTPError(url="http://x", code=code, msg="m",
                                  hdrs={}, fp=io.BytesIO(body.encode()))


class PatchSettingsRouteTests(unittest.TestCase):

    def test_patch_uses_only_system_route(self):
        client = AxeOSClient("1.2.3.4", retries=2)
        with mock.patch("urllib.request.urlopen", return_value=_ok()) as up:
            self.assertTrue(client.patch_settings(1300, 850))
            self.assertEqual(up.call_count, 1)
            self.assertIn(SETTINGS_PATH, up.call_args[0][0].full_url)
            self.assertTrue(client.patch_settings(1280, 850))
            self.assertEqual(up.call_count, 2)
            for call in up.call_args_list:
                self.assertIn(SETTINGS_PATH, call[0][0].full_url)
                self.assertNotIn("/api/system/info", call[0][0].full_url)

    def test_unknown_route_fails_without_fallback(self):
        client = AxeOSClient("1.2.3.4", retries=3)
        with mock.patch(
                "urllib.request.urlopen",
                side_effect=_http_error(404, '{"error":"unknown route"}')) as up:
            self.assertFalse(client.patch_settings(1300, 850))
            self.assertEqual(up.call_count, 1)
            for call in up.call_args_list:
                self.assertNotIn("/api/system/info", call[0][0].full_url)

    def test_body_marker_alone_fails_without_fallback(self):
        client = AxeOSClient("1.2.3.4", retries=3)
        with mock.patch(
                "urllib.request.urlopen",
                side_effect=_http_error(500, '{"error":"unknown route"}')) as up:
            self.assertFalse(client.patch_settings(1300, 850))
            self.assertEqual(up.call_count, 1)
            for call in up.call_args_list:
                self.assertNotIn("/api/system/info", call[0][0].full_url)

    def test_no_fallback_on_network_error(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")) as up:
            self.assertFalse(client.patch_settings(1300, 850))
            self.assertEqual(up.call_count, 1)

    def test_auth_error_no_retry_no_fallback(self):
        client = AxeOSClient("1.2.3.4", retries=3)
        with mock.patch(
                "urllib.request.urlopen",
                side_effect=_http_error(401)) as up:
            self.assertFalse(client.patch_settings(1300, 850))
            self.assertEqual(up.call_count, 1)

    def test_unknown_route_not_retried(self):
        """A 404 must not burn the retry budget on the same route."""
        client = AxeOSClient("1.2.3.4", retries=3)
        with mock.patch(
                "urllib.request.urlopen",
                side_effect=_http_error(404, '{"error":"unknown route"}')) as up:
            self.assertFalse(client.get_info())
            self.assertEqual(up.call_count, 1)


class GetInfoTests(unittest.TestCase):

    def test_get_info_parses_json(self):
        client = AxeOSClient("1.2.3.4")
        payload = json.dumps({"frequency": 850, "coreVoltage": 1280})
        with mock.patch("urllib.request.urlopen",
                        return_value=_ok(payload)):
            self.assertEqual(client.get_info(),
                             {"frequency": 850, "coreVoltage": 1280})

    def test_get_info_returns_none_on_error(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")):
            self.assertIsNone(client.get_info())


if __name__ == "__main__":
    unittest.main()
