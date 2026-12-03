import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


test_environment = {
    "TENANT_ID": "test",
    "CLIENT_ID": "test",
    "CLIENT_SECRET": "test",
    "COPILOTSTUDIOAGENT__ENVIRONMENTID": "test",
    "COPILOTSTUDIOAGENT__SCHEMANAME": "test",
    "REDIRECT_URI": "https://app.example/auth/callback",
    "SESSION_SECRET": "test",
}
with patch.dict(os.environ, test_environment, clear=True):
    from app import main
    from app.config import Settings


class AppTests(unittest.TestCase):
    def test_redirect_uri_is_required(self):
        with patch.dict(os.environ, test_environment, clear=True):
            del os.environ["REDIRECT_URI"]
            with self.assertRaisesRegex(RuntimeError, "REDIRECT_URI"):
                Settings.from_env()

    def test_login_uses_configured_redirect_not_request_host(self):
        msal_app = Mock()
        msal_app.initiate_auth_code_flow.return_value = {"auth_uri": "https://login.example"}
        request = SimpleNamespace(session={}, headers={"host": "untrusted.example"})
        with patch.object(main, "_msal_app", return_value=msal_app):
            main.login(request)
        self.assertEqual(
            msal_app.initiate_auth_code_flow.call_args.kwargs["redirect_uri"],
            "https://app.example/auth/callback",
        )

    def test_non_message_activity_is_not_logged(self):
        activity = SimpleNamespace(type="event", text="private data")
        with patch.object(main, "_dump"), self.assertLogs(main.logger, level="INFO") as logs:
            self.assertIsNone(main._serialize(activity))
        self.assertNotIn("private data", "\n".join(logs.output))

    def test_stream_error_does_not_expose_exception(self):
        async def broken_events():
            raise RuntimeError("private data")
            yield

        async def collect():
            response = main._ndjson(broken_events())
            return [json.loads(chunk) async for chunk in response.body_iterator]

        with self.assertLogs(main.logger, level="ERROR") as logs:
            events = asyncio.run(collect())
        self.assertEqual(events[0], {"type": "error", "text": "The agent call failed."})
        self.assertEqual(events[1], {"type": "done"})
        self.assertNotIn("private data", "\n".join(logs.output))

    def test_frontend_is_present(self):
        self.assertTrue((main.STATIC_DIR / "index.html").is_file())


if __name__ == "__main__":
    unittest.main()
