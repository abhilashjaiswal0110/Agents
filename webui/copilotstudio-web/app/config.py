import os
from dataclasses import dataclass


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    client_id: str
    client_secret: str
    environment_id: str
    schema_name: str
    m365_schema_name: str
    redirect_uri: str
    session_secret: str
    cookie_secure: bool

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            tenant_id=_required("TENANT_ID"),
            client_id=_required("CLIENT_ID"),
            client_secret=_required("CLIENT_SECRET"),
            environment_id=_required("COPILOTSTUDIOAGENT__ENVIRONMENTID"),
            schema_name=_required("COPILOTSTUDIOAGENT__SCHEMANAME"),
            m365_schema_name=os.environ.get("COPILOTSTUDIOAGENT__M365_SCHEMANAME", ""),
            redirect_uri=_required("REDIRECT_URI"),
            session_secret=_required("SESSION_SECRET"),
            cookie_secure=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
        )
