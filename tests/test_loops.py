"""The long-running loops survive a failure inside one message: they are driven here through their real `run`."""

import asyncio
import json
import sys
import types

import pytest

from print_warden import config, ha_events, mqtt_entities


class _HAWS:
    def __init__(self, events):
        self.replies = [{"type": "auth_required"}, {"type": "auth_ok"}]
        self.events = list(events)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def recv(self):
        return json.dumps(self.replies.pop(0))

    async def send(self, m):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.events:
            raise StopAsyncIteration
        return json.dumps(self.events.pop(0))


def _tap(action):
    return {"type": "event", "event": {"data": {"action": action}}}


async def test_a_tap_that_fails_does_not_stop_later_taps(monkeypatch):
    sessions = [_HAWS([_tap("PRINT_WARDEN_START_a"), _tap("PRINT_WARDEN_START_b")])]

    def connect(*a, **kw):
        if not sessions:
            raise asyncio.CancelledError
        return sessions.pop(0)

    async def sleep(s):
        pass

    seen = []

    async def on_action(action, data):
        seen.append(action)
        if action.endswith("_a"):
            raise RuntimeError("bug in one tap")

    monkeypatch.setattr(ha_events.websockets, "connect", connect)
    monkeypatch.setattr(ha_events, "asyncio", types.SimpleNamespace(sleep=sleep))
    cfg = config.HomeAssistant(url="http://ha", webhook_id="w", token="t")
    with pytest.raises(asyncio.CancelledError):  # stopped by the test, not by the bug
        await ha_events.watch_notification_actions(cfg, on_action)
    assert seen == ["PRINT_WARDEN_START_a", "PRINT_WARDEN_START_b"]


async def test_entities_that_fail_to_read_are_tried_again(monkeypatch):
    published = []

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def publish(self, topic, payload, retain=False):
            published.append(topic)

    fake = types.SimpleNamespace(
        Client=Client, Will=lambda *a, **kw: None, MqttError=type("E", (Exception,), {})
    )
    monkeypatch.setitem(sys.modules, "aiomqtt", fake)
    reads = []

    def snapshot():
        reads.append(1)
        if len(reads) == 1:
            raise RuntimeError("one bad read")
        if len(reads) == 3:
            raise asyncio.CancelledError
        return {}

    m = mqtt_entities.MqttEntities(config.Mqtt(host="broker"), "0")
    with pytest.raises(asyncio.CancelledError):
        await m.run(snapshot, interval_s=0)
    assert len(reads) == 3  # read again after the failure
    assert published[-1] == mqtt_entities.AVAILABILITY  # went offline cleanly on stop
