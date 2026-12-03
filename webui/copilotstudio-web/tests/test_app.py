import asyncio
import json
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException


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
    def setUp(self):
        main.TOKEN_CACHES.clear()
        main.CONVERSATION_OWNERS.clear()
        main.SESSION_LAST_SEEN.clear()
        main.PENDING_SIGN_INS.clear()
        main.LOGIN_ATTEMPTS.clear()

    def test_redirect_uri_is_required(self):
        with patch.dict(os.environ, test_environment, clear=True):
            del os.environ["REDIRECT_URI"]
            with self.assertRaisesRegex(RuntimeError, "REDIRECT_URI"):
                Settings.from_env()

    def test_login_uses_configured_redirect_not_request_host(self):
        msal_app = Mock()
        msal_app.initiate_auth_code_flow.return_value = {"auth_uri": "https://login.example"}
        request = SimpleNamespace(session={}, headers={"host": "untrusted.example"},
                                  client=SimpleNamespace(host="127.0.0.1"))
        with patch.object(main, "_msal_app", return_value=msal_app):
            main.login(request)
        self.assertEqual(
            msal_app.initiate_auth_code_flow.call_args.kwargs["redirect_uri"],
            "https://app.example/auth/callback",
        )

    def test_login_rotates_existing_session_and_conversations(self):
        main.TOKEN_CACHES["old"] = Mock()
        main.CONVERSATION_OWNERS["old-conversation"] = ("old", "agent")
        request = SimpleNamespace(session={"sid": "old", "signed_in": True},
                                  client=SimpleNamespace(host="127.0.0.1"))
        msal_app = Mock()
        msal_app.initiate_auth_code_flow.return_value = {"auth_uri": "https://login.example"}
        with patch.object(main, "_msal_app", return_value=msal_app):
            main.login(request)
        self.assertNotEqual(request.session["sid"], "old")
        self.assertNotIn("old", main.TOKEN_CACHES)
        self.assertNotIn("old-conversation", main.CONVERSATION_OWNERS)
        self.assertNotIn("signed_in", request.session)

    def test_callback_binds_token_to_authenticated_account(self):
        msal_app = Mock()
        msal_app.acquire_token_by_auth_code_flow.return_value = {"id_token_claims": {"name": "New"}}
        msal_app.get_accounts.return_value = [{"home_account_id": "new"}]
        main.PENDING_SIGN_INS["new-session"] = main.time.monotonic()
        request = SimpleNamespace(session={"sid": "new-session", "auth_flow": {"state": "test"}}, query_params={})
        with patch.object(main, "_msal_app", return_value=msal_app):
            main.callback(request)
            msal_app.get_accounts.return_value = [
                {"home_account_id": "old"}, {"home_account_id": "new"}
            ]
            msal_app.acquire_token_silent.return_value = {"access_token": "new-token"}
            self.assertEqual(main._access_token(request), "new-token")
        self.assertEqual(msal_app.acquire_token_silent.call_args.kwargs["account"]["home_account_id"], "new")

    def test_callback_rejects_ambiguous_accounts(self):
        msal_app = Mock()
        msal_app.acquire_token_by_auth_code_flow.return_value = {}
        msal_app.get_accounts.return_value = [{"home_account_id": "one"}, {"home_account_id": "two"}]
        request = SimpleNamespace(session={"sid": "ambiguous", "auth_flow": {"state": "test"}}, query_params={})
        with patch.object(main, "_msal_app", return_value=msal_app):
            with self.assertRaises(HTTPException):
                main.callback(request)
        self.assertEqual(request.session, {})

    def test_callback_rejects_invalid_auth_response_without_details(self):
        msal_app = Mock()
        msal_app.acquire_token_by_auth_code_flow.side_effect = ValueError("private data")
        request = SimpleNamespace(session={"sid": "bad", "auth_flow": {"state": "test"}}, query_params={})
        with patch.object(main, "_msal_app", return_value=msal_app):
            with self.assertRaises(HTTPException) as error:
                main.callback(request)
        self.assertEqual(error.exception.status_code, 400)
        self.assertNotIn("private data", error.exception.detail)
        self.assertEqual(request.session, {})

    def test_expired_session_clears_server_state(self):
        main.TOKEN_CACHES["expired"] = Mock()
        main.CONVERSATION_OWNERS["expired-conversation"] = ("expired", "agent")
        request = SimpleNamespace(session={"sid": "expired", "signed_in": True, "account_id": "id"})
        msal_app = Mock()
        msal_app.get_accounts.return_value = [{"home_account_id": "id"}]
        msal_app.acquire_token_silent.return_value = None
        with patch.object(main, "_msal_app", return_value=msal_app):
            with self.assertRaises(HTTPException):
                main._access_token(request)
        self.assertEqual(request.session, {})
        self.assertNotIn("expired", main.TOKEN_CACHES)
        self.assertNotIn("expired-conversation", main.CONVERSATION_OWNERS)

    def test_idle_sessions_expire_with_conversations(self):
        main.SESSION_LAST_SEEN["expired"] = 1
        main.SESSION_LAST_SEEN["active"] = 100
        main.TOKEN_CACHES["expired"] = Mock()
        main.CONVERSATION_OWNERS["old"] = ("expired", "agent")
        main.CONVERSATION_OWNERS["new"] = ("active", "agent")
        with patch.object(main, "SESSION_TTL", 50), patch.object(main.time, "monotonic", return_value=100):
            main._prune_sessions()
        self.assertNotIn("expired", main.SESSION_LAST_SEEN)
        self.assertNotIn("expired", main.TOKEN_CACHES)
        self.assertNotIn("old", main.CONVERSATION_OWNERS)
        self.assertIn("new", main.CONVERSATION_OWNERS)

    def test_new_sessions_are_bounded(self):
        main.PENDING_SIGN_INS["pending"] = main.time.monotonic()
        with patch.object(main, "MAX_PENDING_SIGN_INS", 1):
            with self.assertRaises(HTTPException) as error:
                main._sid(SimpleNamespace(session={}))
        self.assertEqual(error.exception.status_code, 503)

    def test_pending_sign_ins_do_not_consume_authenticated_capacity(self):
        main.PENDING_SIGN_INS["pending"] = main.time.monotonic()
        with patch.object(main, "MAX_SESSIONS", 1), patch.object(main, "MAX_PENDING_SIGN_INS", 2):
            sid = main._sid(SimpleNamespace(session={}))
        self.assertIn(sid, main.PENDING_SIGN_INS)
        self.assertEqual(len(main.SESSION_LAST_SEEN), 0)

    def test_pending_sign_in_expires_and_clears_cache(self):
        main.PENDING_SIGN_INS["pending"] = 1
        main.TOKEN_CACHES["pending"] = Mock()
        with patch.object(main, "PENDING_TTL", 10), patch.object(main.time, "monotonic", return_value=11):
            main._prune_sessions()
        self.assertNotIn("pending", main.PENDING_SIGN_INS)
        self.assertNotIn("pending", main.TOKEN_CACHES)

    def test_login_rate_limit_expires(self):
        request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
        with patch.object(main, "MAX_LOGIN_ATTEMPTS", 2), patch.object(main.time, "monotonic", return_value=1):
            main._limit_login(request)
            main._limit_login(request)
            with self.assertRaises(HTTPException) as error:
                main._limit_login(request)
        self.assertEqual(error.exception.status_code, 429)
        with patch.object(main.time, "monotonic", return_value=1 + main.LOGIN_WINDOW):
            main._limit_login(request)

    def test_callback_rejects_full_authenticated_pool(self):
        msal_app = Mock()
        msal_app.acquire_token_by_auth_code_flow.return_value = {}
        msal_app.get_accounts.return_value = [{"home_account_id": "new"}]
        main.PENDING_SIGN_INS["pending"] = main.time.monotonic()
        main.SESSION_LAST_SEEN["active"] = main.time.monotonic()
        request = SimpleNamespace(session={"sid": "pending", "auth_flow": {"state": "test"}}, query_params={})
        with patch.object(main, "_msal_app", return_value=msal_app), patch.object(main, "MAX_SESSIONS", 1):
            with self.assertRaises(HTTPException) as error:
                main.callback(request)
        self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn("pending", main.PENDING_SIGN_INS)
        self.assertIn("active", main.SESSION_LAST_SEEN)

    def test_new_conversations_are_bounded(self):
        main.SESSION_LAST_SEEN["active"] = main.time.monotonic()
        main.CONVERSATION_OWNERS["existing"] = ("active", "agent")
        async def started(_):
            yield SimpleNamespace(type="event", conversation=SimpleNamespace(id="new"))
        request = SimpleNamespace(session={"sid": "active"})
        with patch.object(main, "_access_token", return_value="token"), \
             patch.object(main, "_client", return_value=SimpleNamespace(start_conversation=started)), \
             patch.object(main, "_dump"), patch.object(main, "MAX_CONVERSATIONS", 1):
            with self.assertRaises(HTTPException) as error:
                asyncio.run(main.start_chat(request))
        self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn("new", main.CONVERSATION_OWNERS)

    def test_chat_token_acquisition_runs_off_event_loop(self):
        loop_thread = threading.get_ident()
        token_threads = []
        def token(_request):
            token_threads.append(threading.get_ident())
            return "token"
        async def empty_start(_):
            if False:
                yield
        request = SimpleNamespace(session={"sid": "test"})
        with patch.object(main, "_access_token", side_effect=token), \
             patch.object(main, "_client", return_value=SimpleNamespace(start_conversation=empty_start)):
            with self.assertRaises(HTTPException):
                asyncio.run(main.start_chat(request))
        self.assertEqual(len(token_threads), 1)
        self.assertNotEqual(token_threads[0], loop_thread)

    def test_suggested_action_preserves_payload(self):
        action = SimpleNamespace(title="Yes", type="imBack", value="approve", text=None, display_text=None)
        activity = SimpleNamespace(
            type="message", suggested_actions=SimpleNamespace(actions=[action]), attachments=[], text=""
        )
        with patch.object(main, "_dump"):
            result = main._serialize(activity)
        self.assertEqual(result["suggestedActions"][0]["value"], "approve")
        self.assertEqual(result["suggestedActions"][0]["type"], "imBack")

    def test_start_failure_is_sanitized(self):
        async def broken_start(_):
            raise RuntimeError("private data")
            yield

        request = SimpleNamespace(session={"sid": "test"})
        client = SimpleNamespace(start_conversation=broken_start)
        with patch.object(main, "_access_token", return_value="token"), \
             patch.object(main, "_client", return_value=client), \
             self.assertLogs(main.logger, level="ERROR") as logs:
            with self.assertRaises(HTTPException) as error:
                asyncio.run(main.start_chat(request))
        self.assertEqual(error.exception.status_code, 502)
        self.assertEqual(error.exception.detail, "The agent call failed.")
        self.assertNotIn("private data", "\n".join(logs.output))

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
