# Copilot Studio agent web UI (Python, delegated auth)

FastAPI backend + static chat page using the Microsoft 365 Agents SDK Copilot Studio client.
Users sign in with Entra ID; the backend holds their tokens and calls the agent on their behalf.

## Prerequisites
1. Agent saved and published; users have access to it.
2. Entra app registration (single tenant):
   - Authentication > add **Web** platform, redirect URI `http://localhost:8000/auth/callback`.
   - API permissions > Power Platform API > Delegated > `CopilotStudio.Copilots.Invoke` (grant consent).
   - Certificates & secrets > client secret (use a certificate or Key Vault in production).
3. Agent metadata: Settings > Advanced > Metadata gives Environment ID and Schema name.

## Run
```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # fill in values
uvicorn app.main:app --reload --port 8000
```
Open http://localhost:8000. Set `REDIRECT_URI` to the exact registered callback URL
when using a public tunnel or another host; it is never derived from request headers.

Run the local tests with `python -m unittest discover -s tests` and
`node --test tests/frontend.test.cjs` (Node.js is needed only for the frontend tests).

## Production notes
- Serve over HTTPS and set `COOKIE_SECURE=true`.
- Session and conversation state is in-memory, expires after eight hours of inactivity,
  and is capped per process; use a shared store (e.g. Redis) for multiple instances.
- Pending sign-ins have a separate five-minute limit and per-client rate limit. Configure
  trusted proxy addresses correctly and use a shared edge rate limiter in production;
  the in-process limit alone does not prevent distributed denial of service.
- Conversations are bound to the signing-in session; do not share them across users.
- Card rendering supports a subset of Adaptive Card elements and submit/open-URL actions.
  If a submission's outcome is unknown, reload to start a new conversation rather than
  retrying the same action.

## Known limitation: connected agents and Microsoft 365 data
Calling a connected agent (e.g. a Work IQ based agent) *through* the orchestrator
over the SDK channel does not give it the signed-in user's Microsoft 365 context, so calendar/mail reads fail
there even though they work in the Copilot Studio portal. Calling that agent directly with the same token works.
Set `COPILOTSTUDIOAGENT__M365_SCHEMANAME` to expose it as a second option in the UI.
Set `DEBUG_ACTIVITY_LOG=<file>` to dump raw agent activities (contains user data; delete after use).
