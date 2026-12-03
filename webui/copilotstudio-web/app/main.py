"""Web UI backend for a Copilot Studio agent (Microsoft 365 Agents SDK, delegated user auth).

Flow: browser -> this backend (session cookie) -> CopilotClient -> Copilot Studio agent.
The user signs in with Entra ID (authorization code flow); the backend holds the
tokens and never exposes them to the browser.
"""
import asyncio
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import msal
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware
from starlette.concurrency import run_in_threadpool

from microsoft_agents.activity import Activity, ActivityTypes, ConversationAccount
from microsoft_agents.copilotstudio.client import ConnectionSettings, CopilotClient

from .config import Settings

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("copilotstudio-web")

settings = Settings.from_env()
POWER_PLATFORM_SCOPES = ["https://api.powerplatform.com/.default"]

@asynccontextmanager
async def lifespan(_app: FastAPI):
    async def cleanup():
        while True:
            await asyncio.sleep(60)
            _prune_sessions()

    task = asyncio.create_task(cleanup())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Copilot Studio Web UI", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    https_only=settings.cookie_secure,
    same_site="lax",
    max_age=8 * 3600,
)

# Per-session server-side state (use Redis or similar when running multiple instances).
TOKEN_CACHES: dict[str, msal.SerializableTokenCache] = {}
CONVERSATION_OWNERS: dict[str, tuple[str, str]] = {}  # conversation id -> (session id, agent schema)
SESSION_LAST_SEEN: dict[str, float] = {}
PENDING_SIGN_INS: dict[str, float] = {}
LOGIN_ATTEMPTS: dict[str, deque[float]] = {}
SESSION_TTL = 8 * 3600
PENDING_TTL = 5 * 60
MAX_SESSIONS = 1000
MAX_PENDING_SIGN_INS = 100
MAX_CONVERSATIONS = 5000
LOGIN_WINDOW = 60
MAX_LOGIN_ATTEMPTS = 5
MAX_TRACKED_CLIENTS = 2000
STATE_LOCK = threading.RLock()


def _remove_session(sid: str) -> None:
    with STATE_LOCK:
        SESSION_LAST_SEEN.pop(sid, None)
        PENDING_SIGN_INS.pop(sid, None)
        TOKEN_CACHES.pop(sid, None)
        for conv_id in [c for c, owner in CONVERSATION_OWNERS.items() if owner[0] == sid]:
            CONVERSATION_OWNERS.pop(conv_id, None)


def _prune_sessions() -> None:
    now = time.monotonic()
    with STATE_LOCK:
        for sid, last_seen in list(SESSION_LAST_SEEN.items()):
            if now - last_seen >= SESSION_TTL:
                _remove_session(sid)
        for sid, created in list(PENDING_SIGN_INS.items()):
            if now - created >= PENDING_TTL:
                _remove_session(sid)


def _limit_login(request: Request) -> None:
    if not request.client or not request.client.host:
        raise HTTPException(status_code=400, detail="Client address unavailable")
    now = time.monotonic()
    with STATE_LOCK:
        for host, attempts in list(LOGIN_ATTEMPTS.items()):
            while attempts and now - attempts[0] >= LOGIN_WINDOW:
                attempts.popleft()
            if not attempts:
                del LOGIN_ATTEMPTS[host]
        host = request.client.host
        if host not in LOGIN_ATTEMPTS:
            if len(LOGIN_ATTEMPTS) >= MAX_TRACKED_CLIENTS:
                raise HTTPException(status_code=429, detail="Too many sign-in requests")
            LOGIN_ATTEMPTS[host] = deque()
        attempts = LOGIN_ATTEMPTS[host]
        if len(attempts) >= MAX_LOGIN_ATTEMPTS:
            raise HTTPException(status_code=429, detail="Too many sign-in requests")
        attempts.append(now)


def _touch_session(sid: str) -> bool:
    now = time.monotonic()
    with STATE_LOCK:
        pending = PENDING_SIGN_INS.get(sid)
        if pending is not None:
            if now - pending >= PENDING_TTL:
                _remove_session(sid)
                return False
            return True
        last_seen = SESSION_LAST_SEEN.get(sid)
        if last_seen is None or now - last_seen >= SESSION_TTL:
            _remove_session(sid)
            return False
        SESSION_LAST_SEEN[sid] = now
        return True


def _msal_app(sid: str) -> msal.ConfidentialClientApplication:
    with STATE_LOCK:
        if not _touch_session(sid):
            raise HTTPException(status_code=401, detail="Session expired, sign in again")
        cache = TOKEN_CACHES.setdefault(sid, msal.SerializableTokenCache())
    return msal.ConfidentialClientApplication(
        settings.client_id,
        authority=f"https://login.microsoftonline.com/{settings.tenant_id}",
        client_credential=settings.client_secret,
        token_cache=cache,
    )


def _sid(request: Request) -> str:
    sid = request.session.get("sid")
    if not sid or not _touch_session(sid):
        _prune_sessions()
        with STATE_LOCK:
            if len(PENDING_SIGN_INS) >= MAX_PENDING_SIGN_INS:
                raise HTTPException(status_code=503, detail="Too many pending sign-ins")
            sid = secrets.token_urlsafe(16)
            PENDING_SIGN_INS[sid] = time.monotonic()
        request.session["sid"] = sid
    return sid


def _access_token(request: Request) -> str:
    sid = request.session.get("sid")
    account_id = request.session.get("account_id")
    if not sid or not account_id or not request.session.get("signed_in"):
        raise HTTPException(status_code=401, detail="Not signed in")
    msal_app = _msal_app(sid)
    accounts = [a for a in msal_app.get_accounts() if a.get("home_account_id") == account_id]
    result = (
        msal_app.acquire_token_silent(POWER_PLATFORM_SCOPES, account=accounts[0])
        if accounts
        else None
    )
    if not result or "access_token" not in result:
        _clear_session(request)
        raise HTTPException(status_code=401, detail="Session expired, sign in again")
    return result["access_token"]


def _client(token: str, schema_name: str) -> CopilotClient:
    conn = ConnectionSettings(
        environment_id=settings.environment_id,
        agent_identifier=schema_name,
        cloud=None,
        copilot_agent_type=None,
        custom_power_platform_cloud=None,
    )
    return CopilotClient(conn, token)


def _owned_schema(request: Request, conversation_id: str) -> str:
    """Return the agent a conversation belongs to, enforcing per-session ownership."""
    with STATE_LOCK:
        owner = CONVERSATION_OWNERS.get(conversation_id)
    if not owner or owner[0] != request.session.get("sid"):
        raise HTTPException(status_code=403, detail="Unknown conversation")
    return owner[1]


def _dump(activity) -> None:
    """Append the full raw activity to a debug file (DEBUG_ACTIVITY_LOG env var)."""
    path = os.environ.get("DEBUG_ACTIVITY_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(activity.model_dump_json(by_alias=True, exclude_none=True) + "\n")


def _serialize(activity) -> dict | None:
    """Convert an agent activity to a UI event; protocol-only activities return None."""
    _dump(activity)
    if activity.type != ActivityTypes.message:
        logger.info("Skipping non-message activity")
        return None
    suggestions = []
    if activity.suggested_actions:
        suggestions = [
            {"title": a.title, "type": a.type, "value": a.value,
             "text": a.text, "displayText": a.display_text}
            for a in activity.suggested_actions.actions or []
        ]
    cards = []
    for att in activity.attachments or []:
        content = att.content
        if hasattr(content, "model_dump"):
            content = content.model_dump(mode="json", by_alias=True, exclude_none=True)
        if isinstance(content, dict):
            cards.append({"contentType": att.content_type, "content": content})
    if not (activity.text or cards or suggestions):
        return None
    return {
        "type": "message",
        "text": activity.text or "",
        "suggestedActions": suggestions,
        "cards": cards,
    }


def _ndjson(events):
    async def gen():
        try:
            async for event in events:
                yield json.dumps(event) + "\n"
        except Exception as exc:
            logger.error("Agent turn failed (%s)", type(exc).__name__)
            yield json.dumps({"type": "error", "text": "The agent call failed."}) + "\n"
        yield json.dumps({"type": "done"}) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")


async def _turn_events(client: CopilotClient, activity_stream):
    async for activity in activity_stream:
        if activity.type == ActivityTypes.end_of_conversation:
            yield {"type": "ended"}
        elif event := _serialize(activity):
            yield event


@app.get("/auth/login")
def login(request: Request):
    _limit_login(request)
    _clear_session(request)
    sid = _sid(request)
    flow = _msal_app(sid).initiate_auth_code_flow(
        POWER_PLATFORM_SCOPES, redirect_uri=settings.redirect_uri
    )
    request.session["auth_flow"] = flow
    return RedirectResponse(flow["auth_uri"])


@app.get("/auth/callback")
def callback(request: Request):
    flow = request.session.pop("auth_flow", None)
    sid = request.session.get("sid")
    if not flow or not sid:
        raise HTTPException(status_code=400, detail="No sign-in in progress")
    msal_app = _msal_app(sid)
    try:
        result = msal_app.acquire_token_by_auth_code_flow(
            flow, dict(request.query_params)
        )
    except ValueError:
        _clear_session(request)
        raise HTTPException(status_code=400, detail="Invalid sign-in response") from None
    if "error" in result:
        logger.warning("Sign-in failed: %s", result.get("error"))
        _clear_session(request)
        raise HTTPException(status_code=401, detail="Sign-in failed")
    accounts = msal_app.get_accounts()
    if len(accounts) != 1 or not accounts[0].get("home_account_id"):
        _clear_session(request)
        raise HTTPException(status_code=401, detail="Sign-in failed")
    with STATE_LOCK:
        if sid not in PENDING_SIGN_INS or not _touch_session(sid):
            _clear_session(request)
            raise HTTPException(status_code=401, detail="Sign-in expired")
        if len(SESSION_LAST_SEEN) >= MAX_SESSIONS:
            _clear_session(request)
            raise HTTPException(status_code=503, detail="Too many active sessions")
        PENDING_SIGN_INS.pop(sid)
        SESSION_LAST_SEEN[sid] = time.monotonic()
    claims = result.get("id_token_claims", {})
    request.session["account_id"] = accounts[0]["home_account_id"]
    request.session["signed_in"] = True
    request.session["name"] = claims.get("name") or claims.get("preferred_username", "")
    return RedirectResponse("/")


def _clear_session(request: Request):
    sid = request.session.get("sid")
    if sid:
        _remove_session(sid)
    request.session.clear()


@app.get("/auth/logout")
def logout(request: Request):
    _clear_session(request)
    return RedirectResponse("/")


@app.get("/api/me")
def me(request: Request):
    if not request.session.get("signed_in"):
        return JSONResponse({"signedIn": False})
    return {
        "signedIn": True,
        "name": request.session.get("name", ""),
        "hasM365Agent": bool(settings.m365_schema_name),
    }


class StartChat(BaseModel):
    agent: str = "main"


@app.post("/api/chat/start")
async def start_chat(request: Request, body: StartChat | None = None):
    token = await run_in_threadpool(_access_token, request)
    agent = body.agent if body else "main"
    if agent == "m365" and settings.m365_schema_name:
        schema_name = settings.m365_schema_name
    else:
        schema_name = settings.schema_name
    messages, conversation_id = [], None
    try:
        client = _client(token, schema_name)
        async for activity in client.start_conversation(True):
            conversation_id = conversation_id or (
                activity.conversation.id if activity.conversation else None
            )
            if m := _serialize(activity):
                messages.append(m)
    except Exception as exc:
        logger.error("Agent conversation start failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="The agent call failed.") from None
    if not conversation_id:
        raise HTTPException(status_code=502, detail="Agent did not start a conversation")
    with STATE_LOCK:
        sid = request.session["sid"]
        if not _touch_session(sid):
            request.session.clear()
            raise HTTPException(status_code=401, detail="Session expired, sign in again")
        if len(CONVERSATION_OWNERS) >= MAX_CONVERSATIONS:
            raise HTTPException(status_code=503, detail="Too many active conversations")
        CONVERSATION_OWNERS[conversation_id] = (sid, schema_name)
    return {"conversationId": conversation_id, "messages": messages}


class ChatMessage(BaseModel):
    conversationId: str
    text: str


@app.post("/api/chat/message")
async def send_message(body: ChatMessage, request: Request):
    token = await run_in_threadpool(_access_token, request)
    client = _client(token, _owned_schema(request, body.conversationId))
    return _ndjson(
        _turn_events(client, client.ask_question(body.text, body.conversationId))
    )


class CardAction(BaseModel):
    conversationId: str
    value: object
    text: str | None = None


@app.post("/api/chat/action")
async def card_action(body: CardAction, request: Request):
    """Submit an Adaptive Card action (e.g. a tool approval) back to the agent."""
    token = await run_in_threadpool(_access_token, request)
    client = _client(token, _owned_schema(request, body.conversationId))
    activity = Activity(
        type="message",
        text=body.text,
        value=body.value,
        conversation=ConversationAccount(id=body.conversationId),
    )
    return _ndjson(_turn_events(client, client.ask_question_with_activity(activity)))


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")
