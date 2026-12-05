"""ntfy: a second push channel for the warden's prompts, with their buttons as signed one-time links.

`Ntfy.send` publishes a prompt to the topic (JSON publish to the server's root, with the topic in the body). Each
button is an ntfy `http` action that POSTs a tap token to `<public_url>/ntfy/tap`; ntfy allows `MAX_ACTIONS`
buttons, and a button that asks for typed text is left to the inbox. A tap on the message opens the inbox.

A tap token is `<payload>.<signature>`: the payload is the action and an expiry, base64url JSON; the signature is an
HMAC with a random secret the warden keeps in its own database (`tap_secret`). It is never the API token, which
every MCP client holds, so no agent can make one. `check` returns the action of a token that is well formed,
correctly signed and unexpired; the server also refuses one already used and one whose prompt is no longer open.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Sequence
from typing import Any, Protocol

import httpx

from .config import Ntfy as NtfyConfig

log = logging.getLogger(__name__)

MAX_ACTIONS = 3
TTL_S = 86400


class Store(Protocol):
    def kv_get(self, k: str, default: str | None = None) -> str | None: ...
    def kv_set(self, k: str, v: str) -> None: ...


def secret(store: Store, name: str = "tap_secret") -> bytes:
    """A signing key made once and kept in the warden's database (never the API token): `tap_secret` for tap
    tokens, `remote_secret` for browser sessions on the public hostname."""
    raw = store.kv_get(name)
    if not raw:
        raw = secrets.token_hex(32)
        store.kv_set(name, raw)
    return bytes.fromhex(raw)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def sign(key: bytes, action: str, now: float | None = None, ttl: float = TTL_S) -> str:
    payload = _b64(
        json.dumps(
            {"a": action, "exp": int((time.time() if now is None else now) + ttl)}
        ).encode()
    )
    sig = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def check(key: bytes, token: str, now: float | None = None) -> str | None:
    """The action a valid, unexpired token carries; None for anything else."""
    payload, _, sig = token.strip().partition(".")
    want = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
    if not (payload and sig and hmac.compare_digest(sig, want)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or int(data.get("exp", 0)) < (
        time.time() if now is None else now
    ):
        return None
    return str(data.get("a") or "") or None


def message(
    cfg: NtfyConfig,
    key: bytes,
    public_url: str,
    title: str,
    body: str,
    actions: Sequence[tuple[str, ...]],
    image: str | None = None,
    click: str | None = None,
) -> dict[str, Any]:
    """The JSON an ntfy server publishes: the prompt with up to `MAX_ACTIONS` signed buttons."""
    plain = [a for a in actions if len(a) < 3 or a[2] != "textInput"]
    more = len(plain) > MAX_ACTIONS or len(plain) < len(actions)
    out: dict[str, Any] = {
        "topic": cfg.topic,
        "title": title,
        "message": body + (" More choices in the inbox." if more else ""),
        "actions": [
            {
                "action": "http",
                "label": a[1],
                "url": f"{public_url}/ntfy/tap",
                "method": "POST",
                "body": sign(key, a[0]),
                "clear": True,
            }
            for a in plain[:MAX_ACTIONS]
        ],
    }
    if click:
        out["click"] = click
    if image:
        out["attach"] = image
    return out


class Ntfy:
    def __init__(
        self,
        cfg: NtfyConfig,
        key: bytes,
        public_url: str,
        click: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg, self.key, self.public_url, self.click = cfg, key, public_url, click
        self._c = client or httpx.AsyncClient(timeout=10)

    async def send(
        self,
        tag: str,
        title: str,
        body: str,
        actions: Sequence[tuple[str, ...]],
        image: str | None = None,
    ) -> bool:
        payload = message(
            self.cfg, self.key, self.public_url, title, body, actions, image, self.click
        )
        headers = (
            {"Authorization": f"Bearer {self.cfg.token}"} if self.cfg.token else {}
        )
        try:
            r = await self._c.post(self.cfg.url, json=payload, headers=headers)
            return r.status_code < 300
        except httpx.HTTPError as e:
            log.warning("ntfy publish failed: %s", e)
            return False
