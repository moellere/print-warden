"""Moonraker websocket client: subscribes to printer objects, merges status updates into one dict,
and reports klippy connection changes. Reconnects forever. Read-only."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import websockets

from .rules import watched_object

log = logging.getLogger(__name__)

SUBSCRIBE = {
    "print_stats": None,
    "display_status": None,
    "virtual_sdcard": ["progress", "is_active"],
    "webhooks": None,
    "extruder": ["temperature", "target", "pressure_advance"],
    "heater_bed": ["temperature", "target"],
    "toolhead": ["homed_axes", "position"],
    "idle_timeout": ["state"],
    "gcode_move": ["gcode_position"],
}

Listener = Callable[[dict[str, Any], str | None], Awaitable[None]]


class MoonrakerClient:
    def __init__(self, ws_url: str, listener: Listener, http_base: str | None = None):
        self.ws_url = ws_url
        self.http_base = http_base
        self.listener = listener
        self.state: dict[str, Any] = {}
        self.connected = False
        self._id = 0

    def _merge(self, update: dict[str, Any]) -> None:
        for obj, fields in update.items():
            if isinstance(fields, dict):
                self.state.setdefault(obj, {}).update(fields)

    async def run(self) -> None:
        while True:
            try:
                async with websockets.connect(
                    self.ws_url, ping_interval=20, max_size=4 * 1024 * 1024
                ) as ws:
                    self.connected = True
                    # whatever Klipper was doing before the drop is unknown until the subscription answers
                    self.state.pop("webhooks", None)
                    log.info("connected %s", self.ws_url)
                    await self._rpc(
                        ws,
                        "printer.objects.subscribe",
                        {"objects": await self._objects()},
                    )
                    async for raw in ws:
                        msg = json.loads(raw)
                        if (
                            "result" in msg
                            and isinstance(msg["result"], dict)
                            and "status" in msg["result"]
                        ):
                            self._merge(msg["result"]["status"])
                            await self._tell("snapshot")
                        m = msg.get("method")
                        if m == "notify_status_update":
                            self._merge(msg["params"][0])
                            await self._tell(None)
                        elif m in (
                            "notify_klippy_disconnected",
                            "notify_klippy_shutdown",
                            "notify_klippy_ready",
                        ):
                            # Klipper sends no status update when it goes away: without this the last "ready" stands
                            self.state.setdefault("webhooks", {})["state"] = {
                                "notify_klippy_disconnected": "disconnected",
                                "notify_klippy_shutdown": "shutdown",
                                "notify_klippy_ready": "ready",
                            }[m]
                            await self._tell(m)
                            if m == "notify_klippy_ready":
                                await self._rpc(
                                    ws,
                                    "printer.objects.subscribe",
                                    {"objects": await self._objects()},
                                )
            except (TimeoutError, OSError, websockets.WebSocketException) as e:
                log.warning("moonraker %s: %s", self.ws_url, e)
            except Exception:
                # a message the loop could not read: reconnect, never stop watching
                log.exception("moonraker %s", self.ws_url)
            finally:
                # every failed attempt, not only the drop: the rule alerts once the outage has lasted a minute,
                # which it can only see if a printer that never comes back keeps reporting it
                self.connected = False
                await self._tell("transport_lost")
            await asyncio.sleep(5)

    async def _tell(self, signal: str | None) -> None:
        """One update to the listener. A failure handling it is logged; it must not end the watch."""
        try:
            await self.listener(self.state, signal)
        except Exception:
            log.exception("moonraker %s: handling %s", self.ws_url, signal or "update")

    async def _objects(self) -> dict[str, Any]:
        """The fixed subscription plus whatever fans, runout and temperature sensors this printer has."""
        objs: dict[str, Any] = dict(SUBSCRIBE)
        if not self.http_base:
            return objs
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{self.http_base}/printer/objects/list")
                r.raise_for_status()
                names = r.json().get("result", {}).get("objects") or []
        except (httpx.HTTPError, ValueError) as e:
            log.info("objects/list unavailable (%s); fixed subscription only", e)
            return objs
        objs.update({n: None for n in names if watched_object(n)})
        return objs

    async def _rpc(self, ws: Any, method: str, params: dict[str, Any]) -> None:
        self._id += 1
        await ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "method": method, "params": params, "id": self._id}
            )
        )


async def upload_gcode(base_url: str, gcode: Path, remote_name: str) -> dict[str, Any]:
    """Stage a gcode file on the printer (root=gcodes). Does not start it. Creates the subdirectory if needed."""
    subdir, _, base = remote_name.rpartition("/")
    async with httpx.AsyncClient(timeout=120) as c:
        if subdir:
            await c.post(
                f"{base_url}/server/files/directory",
                params={"path": f"gcodes/{subdir}"},
            )
        with gcode.open("rb") as f:
            r = await c.post(
                f"{base_url}/server/files/upload",
                data={"root": "gcodes", "path": subdir},
                files={"file": (base, f, "text/plain")},
            )
        r.raise_for_status()
        return r.json()


async def start_print(base_url: str, remote_name: str) -> dict[str, Any]:
    """Start a staged gcode file. Callers must run policy.can_start first."""
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            f"{base_url}/printer/print/start", params={"filename": remote_name}
        )
        r.raise_for_status()
        return r.json()


async def power(base_url: str, device: str, action: str | None = None) -> str:
    """Query (action=None) or switch a Moonraker power device. Returns the device state."""
    async with httpx.AsyncClient(timeout=15) as c:
        if action:
            r = await c.post(
                f"{base_url}/machine/device_power/device",
                params={"device": device, "action": action},
            )
        else:
            r = await c.get(
                f"{base_url}/machine/device_power/device", params={"device": device}
            )
        r.raise_for_status()
        return str(r.json().get("result", {}).get(device, "unknown"))


async def cancel_print(base_url: str) -> None:
    """Cancel the running print and switch the heaters off. Called for an operator's Cancel tap on a notification
    bound to that job, or when a paused print runs past `policy.paused_cancel_minutes` unanswered."""
    async with httpx.AsyncClient(timeout=30) as c:
        (await c.post(f"{base_url}/printer/print/cancel")).raise_for_status()
    await heaters_off(base_url)


def why(e: Exception) -> str:
    """An error in words: httpx's timeouts carry no message of their own."""
    if isinstance(e, httpx.TimeoutException):
        return str(e) or "no answer in time"
    return str(e) or type(e).__name__


async def heaters_off(base_url: str) -> None:
    """Klipper's TURN_OFF_HEATERS. Klipper's own CANCEL_PRINT leaves the heaters on unless the printer's cancel macro
    switches them off, and a print that ends in an error leaves them as they were."""
    await gcode_script(base_url, "TURN_OFF_HEATERS", timeout=30)


async def pause_print(base_url: str) -> None:
    """Pause the running print. Only called for an operator's Pause tap on a notification bound to that job."""
    async with httpx.AsyncClient(timeout=30) as c:
        (await c.post(f"{base_url}/printer/print/pause")).raise_for_status()


async def resume_print(base_url: str) -> None:
    """Resume a paused print. Only called for an operator's Resume tap on a notification bound to that job."""
    async with httpx.AsyncClient(timeout=30) as c:
        (await c.post(f"{base_url}/printer/print/resume")).raise_for_status()


async def gcode_script(base_url: str, script: str, timeout: float = 120) -> None:
    """Run G-code and wait for it to finish. Callers: the opt-in bed-pose rehome (G28 Y + a Y move) and heaters_off."""
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(f"{base_url}/printer/gcode/script", params={"script": script})
        r.raise_for_status()


async def gcode_store(base_url: str, count: int = 40) -> list[dict[str, Any]]:
    """The last `count` gcode commands and responses Moonraker kept (oldest first): where Klipper's `!! ` errors are."""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base_url}/server/gcode_store", params={"count": count})
        r.raise_for_status()
        return list(r.json().get("result", {}).get("gcode_store") or [])


async def health_inputs(base_url: str) -> dict[str, Any]:
    """What printer health compares (read-only): parsed settings, pending SAVE_CONFIG, saved meshes, the host and MCU
    firmware versions, and the update manager's view (empty when it is not enabled)."""
    async with httpx.AsyncClient(timeout=15) as c:
        objs = (await c.get(f"{base_url}/printer/objects/list")).json()["result"][
            "objects"
        ]
        mcus = [o for o in objs if o == "mcu" or o.startswith("mcu ")]
        query = "&".join(
            ["configfile=settings,save_config_pending", "bed_mesh=profiles", *mcus]
        )
        st = (await c.get(f"{base_url}/printer/objects/query?{query}")).json()[
            "result"
        ]["status"]
        info = (await c.get(f"{base_url}/printer/info")).json()["result"]
        r = await c.get(
            f"{base_url}/machine/update/status", params={"refresh": "false"}
        )
        updates = (
            r.json().get("result", {}).get("version_info", {})
            if r.status_code == 200
            else {}
        )
    cfg = st.get("configfile") or {}
    return {
        "settings": cfg.get("settings") or {},
        "save_pending": bool(cfg.get("save_config_pending")),
        "bed_mesh": st.get("bed_mesh") or {},
        "host": info.get("software_version"),
        "mcus": {
            ("mcu" if m == "mcu" else m[4:]): str(
                (st.get(m) or {}).get("mcu_version") or ""
            )
            for m in mcus
        },
        "updates": updates,
    }


async def history(base_url: str, limit: int = 50) -> list[dict[str, Any]]:
    """Recent print history, newest first (Moonraker [history] component)."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            f"{base_url}/server/history/list", params={"limit": limit, "order": "desc"}
        )
        r.raise_for_status()
        return list(r.json().get("result", {}).get("jobs") or [])


async def config_files(base_url: str) -> list[dict[str, Any]]:
    """Every file under Moonraker's `config` root: path (relative), modified, size."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{base_url}/server/files/list", params={"root": "config"})
        r.raise_for_status()
        return list(r.json().get("result") or [])


async def config_file(base_url: str, path: str) -> str:
    """One config file's text, read through Moonraker's file manager."""
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(f"{base_url}/server/files/config/{quote(path)}")
        r.raise_for_status()
        return r.text


async def klippy_state(base_url: str) -> str:
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base_url}/server/info")
        r.raise_for_status()
        return str(r.json().get("result", {}).get("klippy_state", "unknown"))


async def klippy_info(base_url: str) -> tuple[str, str]:
    """Klipper's state and the message it gives for it. Moonraker answers for a Klipper that is not connected."""
    state = await klippy_state(base_url)
    if state not in ("shutdown", "error"):
        return state, ""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base_url}/printer/info")
        if r.is_error:  # Klipper went away between the two reads
            return state, ""
        return state, str(r.json().get("result", {}).get("state_message") or "")


async def firmware_restart(base_url: str) -> None:
    async with httpx.AsyncClient(timeout=15) as c:
        (await c.post(f"{base_url}/printer/firmware_restart")).raise_for_status()


async def bring_up(
    base_url: str, device: str, timeout_s: float = 100.0, max_restarts: int = 3
) -> tuple[bool, list[str]]:
    """Power the printer on and coax Klipper to ready. After USB-backfed MCU comm loss the first FIRMWARE_RESTART
    only reconnects (state -> error) and a second one resets it; this loop issues up to `max_restarts`."""
    steps: list[str] = []
    t0 = asyncio.get_event_loop().time()
    steps.append(f"power {device}: {await power(base_url, device, 'on')}")
    last_restart = t0 - 100
    restarts = 0
    while asyncio.get_event_loop().time() - t0 < timeout_s:
        await asyncio.sleep(5)
        st = await klippy_state(base_url)
        now = asyncio.get_event_loop().time()
        if st == "ready":
            steps.append(f"klippy ready after {now - t0:.0f}s")
            return True, steps
        if (
            st in ("shutdown", "error", "disconnected")
            and now - last_restart >= 12
            and restarts < max_restarts
        ):
            await firmware_restart(base_url)
            restarts += 1
            last_restart = now
            steps.append(
                f"FIRMWARE_RESTART #{restarts} at {now - t0:.0f}s (klippy was {st})"
            )
    steps.append(
        f"gave up after {timeout_s:.0f}s, klippy {await klippy_state(base_url)}"
    )
    return False, steps
