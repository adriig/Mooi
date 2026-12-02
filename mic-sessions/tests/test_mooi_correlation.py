import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from mic_sessions.shared import mooi
from mic_sessions.shared.auth import Caller
from mic_sessions.shared.logging import correlation_id_var
from mic_sessions.shared.web import ApiException


class MooiCorrelationTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_propagates_correlation_id_and_preserves_safe_error_contract(self):
        token = correlation_id_var.set("corr-test-100")
        self.addCleanup(correlation_id_var.reset, token)
        caller = Caller(uuid4(), uuid4(), "player", "bearer-secret", 9999999999)
        self.assertEqual(mooi._bearer(caller)["X-Correlation-Id"], "corr-test-100")
        with patch.object(mooi, "get_settings", return_value=SimpleNamespace(service_token="service")):
            self.assertEqual(mooi._service_headers(None)["X-Correlation-Id"], "corr-test-100")
        request = httpx.Request("POST", "http://mic-mooi/internal/items?secret=hidden")
        cases = ((200, b'{"ok":true}', None),
                 (422, b'{"message":"Safe validation message"}', 422),
                 (503, b'{"message":"sensitive upstream detail"}', 502))
        for status_code, body, expected_error in cases:
            response = httpx.Response(status_code, content=body, request=request)
            client = AsyncMock()
            client.request.return_value = response
            with patch.object(mooi, "get_http_client", return_value=client), \
                 patch.object(mooi, "get_settings", return_value=SimpleNamespace(
                     mooi_api_base_url="http://mic-mooi", service_token="service")):
                if expected_error is None:
                    result = await mooi._send("POST", "/internal/items", None, "Safe fallback")
                    self.assertEqual(result, {"ok": True})
                else:
                    with self.assertRaises(ApiException) as raised:
                        await mooi._send("POST", "/internal/items", None, "Safe fallback")
                    self.assertEqual(raised.exception.status_code, expected_error)
                    self.assertEqual(raised.exception.message,
                                     "Safe validation message" if status_code == 422 else "Upstream service failure")
                sent_headers = client.request.call_args.kwargs["headers"]
                self.assertEqual(sent_headers["X-Correlation-Id"], "corr-test-100")

    async def test_transport_failure_is_safe_and_logged_without_query_or_body(self):
        token = correlation_id_var.set("corr-transport")
        self.addCleanup(correlation_id_var.reset, token)
        client = AsyncMock()
        client.request.side_effect = httpx.ConnectError("private transport detail")
        with patch.object(mooi, "get_http_client", return_value=client), \
             patch.object(mooi, "get_settings", return_value=SimpleNamespace(
                 mooi_api_base_url="http://mic-mooi", service_token="service")), \
             self.assertLogs("sessions.upstream", level="WARNING") as captured, \
             self.assertRaises(ApiException) as raised:
            await mooi._send("GET", "/internal/items?token=hidden", None, "Safe fallback")
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.message, "Upstream service failure")
        self.assertIn("service=mic-mooi", captured.output[0])
        self.assertIn("status=0", captured.output[0])
        self.assertIn("correlation_id=corr-transport", captured.output[0])
        self.assertNotIn("hidden", captured.output[0])
        self.assertNotIn("private transport detail", captured.output[0])
