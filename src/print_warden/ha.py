"""Home Assistant: webhook alerts and light control. The only write path the warden has."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, cast

import httpx

from .config import HomeAssistant

log = logging.getLogger(__name__)


class HAClient:
    def __init__(self, cfg: HomeAssistant):
        self.cfg = cfg
        self._c = httpx.AsyncClient(
            base_url=cfg.url,
            verify=cfg.verify_tls,
            timeout=10,
            headers={"Authorization": f"Bearer {cfg.token}"} if cfg.token else {},
        )
        self.on_prompt: Callable[..., None] | None = None
        """Told of every button prompt as it is sent (tag, title, message, actions, image): the web inbox."""
        self.on_clear: Callable[[str], None] | None = None
        self.push: Callable[..., Awaitable[bool]] | None = None
        """Another channel every prompt also goes to (ntfy): awaited with (tag, title, message, actions, image)."""
        self.push_only = False
        """Prompts go only to `push`, not to the companion app."""
        self.inbox_url: str | None = None
        """Where a tap on a prompt's body goes when no `click_url` is given (the inbox, when sign-in is on)."""

    async def alert(
        self,
        printer: str,
        severity: str,
        title: str,
        message: str,
        snapshot_url: str | None = None,
    ) -> bool:
        payload = {
            "printer": printer,
            "severity": severity,
            "title": title,
            "message": message,
            "snapshot_url": snapshot_url or "",
        }
        try:
            r = await self._c.post(f"/api/webhook/{self.cfg.webhook_id}", json=payload)
            return r.status_code < 300
        except httpx.HTTPError as e:
            log.warning("alert failed: %s", e)
            return False

    async def notify_actionable(
        self,
        title: str,
        message: str,
        actions: Sequence[tuple[str, ...]],
        image: str | None = None,
        tag: str | None = None,
        sticky: bool = True,
        persistent: bool = False,
        click_url: str | None = None,
    ) -> bool:
        """Every button prompt is `sticky` (Android companion): a tap on its body does not dismiss it, so the
        buttons stay until they are used, the card is swiped away, or `clear_notification` withdraws it.
        `persistent` also stops the swipe; use it only for prompts the warden withdraws itself (start, skip, expiry).
        A body tap opens `click_url`, by default the inbox (or the attached image), instead of the companion app's
        start page. The prompt is recorded for the inbox before it is sent, so a failed send is still answerable."""
        if self.on_prompt:
            self.on_prompt(tag or "print_warden_job", title, message, actions, image)
        pushed = False
        if self.push:
            pushed = await self.push(
                tag or "print_warden_job", title, message, actions, image
            )
            if self.push_only:
                return pushed
        if not self.cfg.notify_service:
            return pushed
        domain, service = self.cfg.notify_service.split(".", 1)
        data: dict[str, Any] = {
            # (action, title) or (action, title, behavior): "textInput" asks for a typed reply (reply_text)
            "actions": [
                {
                    "action": a[0],
                    "title": a[1],
                    **({"behavior": a[2]} if len(a) > 2 else {}),
                }
                for a in actions
            ],
            "tag": tag or "print_warden_job",
            "channel": "Print warden",
            "importance": "high",
        }
        if sticky:
            data["sticky"] = True
        if persistent:
            data["persistent"] = True
        if image:
            data["image"] = image
        if click_url or self.inbox_url or image:
            data["clickAction"] = click_url or self.inbox_url or image
        try:
            r = await self._c.post(
                f"/api/services/{domain}/{service}",
                json={"title": title, "message": message, "data": data},
            )
            return r.status_code < 300 or pushed
        except httpx.HTTPError as e:
            log.warning("actionable notify failed: %s", e)
            return pushed

    async def set_state(
        self, entity_id: str, state: str, attributes: dict[str, Any]
    ) -> bool:
        """Create or update an entity through HA's REST states API."""
        try:
            r = await self._c.post(
                f"/api/states/{entity_id}",
                json={"state": state, "attributes": attributes},
            )
            return r.status_code < 300
        except httpx.HTTPError as e:
            log.warning("set_state %s: %s", entity_id, e)
            return False

    async def clear_notification(self, tag: str) -> bool:
        """Withdraw an actionable notification from the phone (HA companion `clear_notification`) and the inbox."""
        if self.on_clear:
            self.on_clear(tag)
        if not self.cfg.notify_service:
            return False
        domain, service = self.cfg.notify_service.split(".", 1)
        try:
            r = await self._c.post(
                f"/api/services/{domain}/{service}",
                json={"message": "clear_notification", "data": {"tag": tag}},
            )
            return r.status_code < 300
        except httpx.HTTPError as e:
            log.warning("clear notification failed: %s", e)
            return False

    async def state(self, entity_id: str) -> str | None:
        try:
            r = await self._c.get(f"/api/states/{entity_id}")
            return r.json().get("state") if r.status_code == 200 else None
        except httpx.HTTPError:
            return None

    async def state_full(self, entity_id: str) -> dict[str, Any] | None:
        """The entity's state with its attributes (unit of measurement and the rest)."""
        try:
            r = await self._c.get(f"/api/states/{entity_id}")
            return cast("dict[str, Any]", r.json()) if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None

    async def call_service(
        self, domain: str, service: str, data: dict[str, Any]
    ) -> bool:
        try:
            r = await self._c.post(f"/api/services/{domain}/{service}", json=data)
            return r.status_code < 300
        except httpx.HTTPError as e:
            log.warning("%s.%s failed: %s", domain, service, e)
            return False

    async def light(self, entity_id: str, on: bool) -> None:
        domain = entity_id.split(".")[0]
        try:
            await self._c.post(
                f"/api/services/{domain}/turn_{'on' if on else 'off'}",
                json={"entity_id": entity_id},
            )
        except httpx.HTTPError as e:
            log.warning("light %s: %s", entity_id, e)

    async def aclose(self) -> None:
        await self._c.aclose()


def obico_event_to_alert(payload: dict[str, Any]) -> tuple[str, str, str, str | None]:
    """Map an Obico webhook payload to (kind, severity, message, img_url)."""
    ev = payload.get("event") or {}
    t = ev.get("type") or "unknown"
    img = payload.get("img_url") or None
    fn = (payload.get("print") or {}).get("filename") or ""
    if t == "PrintFailure":
        if ev.get("print_paused"):
            return (
                "obico_failure",
                "critical",
                f"Obico detected a failure and paused {fn}",
                img,
            )
        if ev.get("is_warning"):
            return (
                "obico_warning",
                "warning",
                f"Obico sees possible failure in {fn}",
                img,
            )
        return "obico_failure", "critical", f"Obico detected a failure in {fn}", img
    loud = {"PrintPaused", "PrintCancelled", "FilamentChange"}
    sev = "warning" if t in loud else "info"
    return f"obico_{t.lower()}", sev, f"Obico: {t} {fn}".strip(), img
