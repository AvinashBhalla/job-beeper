import unittest
import asyncio
import json
from unittest.mock import MagicMock, patch

from v2 import llm_router, posthog_client, posthog_logs


class PosthogSafetyTests(unittest.TestCase):
    def test_configuration_rejects_insecure_or_embedded_credentials(self):
        for host in ("http://example.com", "https://user:pass@example.com", "https://example.com/path", "https://example.com?token=x", "https://example.com:99999"):
            with self.subTest(host=host), patch.dict("os.environ", {"POSTHOG_PROJECT_TOKEN": "token", "POSTHOG_HOST": host}):
                self.assertIsNone(posthog_client.posthog_config())
        with patch.dict("os.environ", {"POSTHOG_PROJECT_TOKEN": "token", "POSTHOG_HOST": "https://example.com/"}):
            self.assertEqual(posthog_client.posthog_config(), ("token", "https://example.com"))

    def test_setup_failure_does_not_break_startup(self):
        with patch.object(posthog_client, "posthog_config", return_value=("token", "https://example.com")), patch.object(posthog_client, "Posthog", side_effect=RuntimeError("secret")):
            self.assertIsNone(posthog_client.create_posthog_client())

    def test_client_exception_capture_is_opt_in_and_strips_email(self):
        event = {"event": "$set", "$set": {"email": "person@example.com", "role": "user"}, "properties": {"$ip": "127.0.0.1", "$request_path": "/private"}}
        self.assertEqual(posthog_client._sanitize_event(event)["$set"], {"role": "user"})
        self.assertEqual(event["properties"], {})
        client = MagicMock()
        with patch.dict("os.environ", {"POSTHOG_DEV_EXCEPTION_AUTOCAPTURE": "true"}), patch.object(posthog_client, "posthog_config", return_value=("token", "https://example.com")), patch.object(posthog_client, "Posthog", return_value=client) as constructor, patch.object(posthog_client.atexit, "register"):
            self.assertIs(posthog_client.create_posthog_client(), client)
        self.assertTrue(constructor.call_args.kwargs["enable_exception_autocapture"])
        self.assertTrue(constructor.call_args.kwargs["privacy_mode"])
        self.assertFalse(constructor.call_args.kwargs["capture_exception_code_variables"])
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(posthog_client.exception_capture_enabled())

    def test_exception_payload_is_allowlisted(self):
        secret = "resume person@example.com https://example.com token=secret"
        event = {"event": "$exception", "distinct_id": secret, "properties": {"$current_url": secret, "$exception_list": [{"type": "ValueError", "value": secret, "stacktrace": {"frames": [{"filename": "/app/v2/radar.py", "lineno": 42, "vars": {"resume": secret}, "context_line": secret}, {"filename": secret}]}}]}}
        sanitized = posthog_client._sanitize_event(event)
        self.assertNotIn(secret, json.dumps(sanitized))
        exception = sanitized["properties"]["$exception_list"][0]
        self.assertEqual(exception["type"], "ValueError")
        self.assertEqual(exception["stacktrace"]["frames"], [{"filename": "radar.py", "lineno": 42}])
        self.assertIsNone(posthog_client._sanitize_event({"event": "$exception", "properties": {}}))

    def test_real_sdk_exception_passes_through_redaction(self):
        events = []
        def before_send(event):
            sanitized = posthog_client._sanitize_event(event)
            events.append(sanitized)
            return sanitized
        client = posthog_client.Posthog("test", host="https://example.com", send=False, before_send=before_send, privacy_mode=True, capture_exception_code_variables=False)
        try:
            try:
                raise ValueError("private resume person@example.com token=abc https://example.com")
            except ValueError as exc:
                client.capture_exception(exc)
            self.assertEqual(len(events), 1)
            self.assertNotIn("person@example.com", json.dumps(events))
            self.assertEqual(events[0]["properties"]["$exception_list"][0]["type"], "ValueError")
        finally:
            client.shutdown()

    def test_browser_config_and_safe_request_capture(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from v2 import radar

        test_app = FastAPI()
        test_app.add_api_route("/api/posthog/config", radar.browser_posthog_config, methods=["GET"])
        with TestClient(test_app, raise_server_exceptions=False) as client:
            with patch.dict("os.environ", {"POSTHOG_BROWSER_ENABLED": "false", "POSTHOG_PROJECT_TOKEN": "token", "POSTHOG_HOST": "https://example.com"}):
                response = client.get("/api/posthog/config")
                self.assertEqual(response.json(), {"enabled": False})
                self.assertEqual(response.headers["cache-control"], "no-store")
            with patch.dict("os.environ", {"POSTHOG_BROWSER_ENABLED": "true", "POSTHOG_PROJECT_TOKEN": "token", "POSTHOG_HOST": "https://example.com"}):
                self.assertEqual(client.get("/api/posthog/config").json(), {"enabled": True, "token": "token", "host": "https://example.com"})
            with patch.dict("os.environ", {"POSTHOG_BROWSER_ENABLED": "true", "POSTHOG_PROJECT_TOKEN": "token", "POSTHOG_HOST": "http://example.com"}):
                self.assertEqual(client.get("/api/posthog/config").json(), {"enabled": False})

        original = ValueError("original")
        async def failing_app(scope, receive, send):
            raise original
        telemetry = MagicMock()
        telemetry.capture_exception.side_effect = RuntimeError("telemetry")
        middleware = radar.SafePosthogExceptionMiddleware(failing_app, telemetry)
        with patch.dict("os.environ", {"POSTHOG_DEV_EXCEPTION_AUTOCAPTURE": "true"}):
            with self.assertRaises(ValueError) as caught:
                asyncio.run(middleware({"type": "http"}, None, None))
        self.assertIs(caught.exception, original)
        telemetry.capture_exception.assert_called_once_with(original)
        telemetry.reset_mock()
        with patch.dict("os.environ", {"POSTHOG_DEV_EXCEPTION_AUTOCAPTURE": "false"}):
            with self.assertRaises(ValueError):
                asyncio.run(middleware({"type": "http"}, None, None))
        telemetry.capture_exception.assert_not_called()

    def test_ai_capture_omits_input_output_and_url(self):
        client = MagicMock()
        with patch.object(llm_router, "posthog_client", client):
            llm_router.capture_ai_generation(provider="groq", model="model", trace_id="trace", input_messages=[{"content": "private prompt"}], request_url="https://example.com?key=secret", latency_seconds=1, output="private output", response_data={"usage": {"prompt_tokens": 4}})
        props = client.capture_ai.call_args.kwargs["properties"]
        self.assertNotIn("$ai_input", props)
        self.assertNotIn("$ai_output_choices", props)
        self.assertNotIn("$ai_request_url", props)
        self.assertEqual(props["$ai_input_tokens"], 4)

    def test_exporter_restart_removes_old_handler_and_flush_failure_still_shuts_down(self):
        with patch.object(posthog_logs, "posthog_config", return_value=("token", "https://example.com")), patch("opentelemetry.exporter.otlp.proto.http._log_exporter.OTLPLogExporter"):
            self.assertTrue(posthog_logs.configure_posthog_log_exporter())
            old_handler = posthog_logs._handler
            provider = posthog_logs._logger_provider
            with patch.object(provider, "force_flush", side_effect=RuntimeError("failed")), patch.object(provider, "shutdown", wraps=provider.shutdown) as shutdown:
                posthog_logs.shutdown_posthog_log_exporter()
                shutdown.assert_called_once()
            self.assertNotIn(old_handler, posthog_logs._posthog_log.handlers)
            self.assertTrue(posthog_logs.configure_posthog_log_exporter())
            self.assertIsNot(old_handler, posthog_logs._handler)
            posthog_logs.shutdown_posthog_log_exporter()


if __name__ == "__main__":
    unittest.main()
