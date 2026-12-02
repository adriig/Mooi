import unittest

import httpx

from mic_sessions.shared import mooi
from mic_sessions.shared.logging import correlation_id_var
from mic_sessions.shared.web import ApiException


class WorkUpstreamErrorsTest(unittest.TestCase):
    def test_validation_error_preserves_explanation_and_correlation_id(self):
        request = httpx.Request("PUT", "http://mic-mooi/work/definition/proposal")
        response = httpx.Response(400, request=request, json={
            "message": "Request validation failed",
            "correlationId": "trace-validation",
            "issues": [{"field": "vision", "message": "must not be blank"}],
        })

        with self.assertRaises(ApiException) as raised:
            mooi._raise_for_status(response, "Work request failed")

        self.assertEqual(400, raised.exception.status_code)
        self.assertEqual("trace-validation", raised.exception.correlation_id)
        self.assertIn("vision: must not be blank", raised.exception.message)

    def test_internal_error_keeps_upstream_correlation_id(self):
        token = correlation_id_var.set("trace-request")
        try:
            request = httpx.Request("PUT", "http://mic-mooi/work/definition/proposal")
            response = httpx.Response(500, request=request,
                                      headers={"X-Correlation-Id": "trace-upstream"}, json={})
            with self.assertRaises(ApiException) as raised:
                mooi._raise_for_status(response, "Work request failed")
            self.assertEqual(502, raised.exception.status_code)
            self.assertEqual("trace-upstream", raised.exception.correlation_id)
            self.assertEqual("Upstream service failure", raised.exception.message)
        finally:
            correlation_id_var.reset(token)


if __name__ == "__main__":
    unittest.main()
