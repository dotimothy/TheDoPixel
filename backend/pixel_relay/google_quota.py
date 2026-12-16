from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

import httpx

from .config import Settings
from .database import utcnow

CALLBACK_PATH = "/api/v1/google-storage/callback"
SCOPE = "https://www.googleapis.com/auth/drive.appdata"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleCallbackLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            isinstance(args, tuple)
            and len(args) == 5
            and isinstance(args[2], str)
            and args[2].startswith(f"{CALLBACK_PATH}?")
        ):
            record.args = (*args[:2], CALLBACK_PATH, *args[3:])
        return True


class GoogleQuotaError(Exception):
    def __init__(self, message: str, *, reconnect: bool = False):
        super().__init__(message)
        self.reconnect = reconnect


@dataclass
class Authorization:
    state: str
    verifier: str
    session: str
    expires: float


class GoogleQuota:
    def __init__(self, settings: Settings):
        self.client_id = settings.google_oauth_client_id.strip()
        self._secret = settings.google_oauth_client_secret.get_secret_value().strip()
        self.origin = settings.google_oauth_origin or f"http://127.0.0.1:{settings.port}"
        self._token_path = settings.data_dir / "google-quota-token"
        self._lock = asyncio.Lock()
        self._authorization: Authorization | None = None
        self._access_token = ""
        self._access_until = 0.0
        self._quota: dict | None = None
        self._quota_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self._secret)

    @property
    def redirect_uri(self) -> str:
        return self.origin + CALLBACK_PATH

    def _load_refresh_token(self) -> str | None:
        try:
            return self._token_path.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def _save_refresh_token(self, token: str) -> None:
        temporary_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._token_path.parent, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(token)
            temporary_path.replace(self._token_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    async def authorization_url(self, session: str) -> str:
        async with self._lock:
            flow = Authorization(
                state=secrets.token_urlsafe(32),
                verifier=secrets.token_urlsafe(64),
                session=session,
                expires=time.monotonic() + 600,
            )
            self._authorization = flow
            challenge = base64.urlsafe_b64encode(hashlib.sha256(flow.verifier.encode()).digest())
            query = urlencode(
                {
                    "client_id": self.client_id,
                    "redirect_uri": self.redirect_uri,
                    "response_type": "code",
                    "scope": SCOPE,
                    "access_type": "offline",
                    "prompt": "consent select_account",
                    "state": flow.state,
                    "code_challenge": challenge.decode().rstrip("="),
                    "code_challenge_method": "S256",
                }
            )
            return f"https://accounts.google.com/o/oauth2/v2/auth?{query}"

    async def _tokens(self, client: httpx.AsyncClient, **grant: str) -> dict:
        response = await client.post(
            TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self._secret,
                **grant,
            },
        )
        payload = response.json()
        if response.is_error or not payload.get("access_token"):
            raise GoogleQuotaError(
                "Google did not authorize storage access.",
                reconnect=payload.get("error") in {"invalid_grant", "invalid_scope"},
            )
        return payload

    def _remember_access_token(self, token: str, expires_in: int) -> None:
        self._access_token = token
        self._access_until = time.monotonic() + max(0, expires_in - 60)

    async def _read_quota(self, client: httpx.AsyncClient, token: str) -> dict:
        response = await client.get(
            "https://www.googleapis.com/drive/v3/about",
            params={"fields": "user(emailAddress),storageQuota(usage,limit)"},
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code == 401:
            raise GoogleQuotaError("Google authorization expired.", reconnect=True)
        response.raise_for_status()
        data = response.json()
        size = data["storageQuota"]
        used = int(size["usage"])
        limit = int(size["limit"]) if "limit" in size else None
        if used < 0 or (limit is not None and limit < 0):
            raise GoogleQuotaError("Google returned invalid storage amounts.")
        return {
            "email": data.get("user", {}).get("emailAddress"),
            "used_bytes": used,
            "limit_bytes": limit,
            "checked_at": utcnow(),
        }

    async def complete(self, session: str, state: str, code: str, *, cancelled: bool) -> str:
        async with self._lock:
            flow = self._authorization
            if (
                not flow
                or flow.expires < time.monotonic()
                or flow.session != session
                or not secrets.compare_digest(flow.state.encode(), state.encode())
            ):
                return "expired"
            self._authorization = None
            if cancelled or not code:
                return "cancelled" if cancelled else "failed"
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    tokens = await self._tokens(
                        client,
                        grant_type="authorization_code",
                        code=code,
                        redirect_uri=self.redirect_uri,
                        code_verifier=flow.verifier,
                    )
                    refresh_token = tokens.get("refresh_token")
                    if not isinstance(refresh_token, str) or not refresh_token:
                        return "failed"
                    quota = await self._read_quota(client, tokens["access_token"])
                    expires = int(tokens.get("expires_in", 0))
                self._save_refresh_token(refresh_token)
                self._remember_access_token(tokens["access_token"], expires)
                self._quota, self._quota_until = quota, time.monotonic() + 300
            except (
                GoogleQuotaError,
                httpx.HTTPError,
                AttributeError,
                ValueError,
                KeyError,
                TypeError,
                OSError,
            ):
                return "failed"
            return "connected"

    async def status(self, origin: str, *, refresh: bool = False) -> dict:
        details = {
            "origin": self.origin,
            "can_connect": origin == self.origin,
            "quota": None,
            "linked": False,
        }
        if not self.configured:
            return {**details, "state": "not_configured"}
        async with self._lock:
            try:
                refresh_token = self._load_refresh_token()
                if not refresh_token:
                    return {**details, "state": "disconnected"}
                details["linked"] = True
                if refresh or time.monotonic() >= self._quota_until:
                    async with httpx.AsyncClient(timeout=8) as client:
                        if time.monotonic() >= self._access_until:
                            tokens = await self._tokens(
                                client, grant_type="refresh_token", refresh_token=refresh_token
                            )
                            self._remember_access_token(
                                tokens["access_token"], int(tokens.get("expires_in", 0))
                            )
                        self._quota = await self._read_quota(client, self._access_token)
                    self._quota_until = time.monotonic() + 300
            except GoogleQuotaError as exc:
                if exc.reconnect:
                    self._access_until = self._quota_until = 0
                    return {**details, "state": "reconnect"}
                return {**details, "state": "unavailable", "quota": self._quota}
            except (httpx.HTTPError, AttributeError, ValueError, KeyError, TypeError, OSError):
                return {**details, "state": "unavailable", "quota": self._quota}
            return {**details, "state": "connected", "quota": self._quota}

    async def disconnect(self) -> None:
        async with self._lock:
            token = self._load_refresh_token()
            if token:
                try:
                    async with httpx.AsyncClient(timeout=8) as client:
                        response = await client.post(
                            "https://oauth2.googleapis.com/revoke", data={"token": token}
                        )
                        revoked = (
                            response.status_code == 400
                            and response.json().get("error") == "invalid_token"
                        )
                        if not revoked:
                            response.raise_for_status()
                except (httpx.HTTPError, ValueError) as exc:
                    raise GoogleQuotaError("Couldn’t disconnect from Google. Try again.") from exc
                self._token_path.unlink(missing_ok=True)
            self._authorization = None
            self._access_token = ""
            self._quota = None
            self._access_until = self._quota_until = 0
