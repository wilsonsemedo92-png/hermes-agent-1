"""The rotation guard's request is consumed in-process, through the native ``/new`` funnel.

The out-of-process cost guard (``rotation-session-wilhelm.py``) cannot rotate a session: the
gateway owns the routing index in memory and rewrites the row from it, which is why 29 database
resets in a row left the same session answering. This module proves the other half: a request file
is honoured by ``GatewayRunner._handle_reset_command``, and it is cleared only once the session id
has actually changed.
"""

import asyncio
import json
from types import SimpleNamespace

from gateway import wroom_session_reset as wsr

KEY = "agent:main:telegram:dm:605864352"


class FakeRunner:
    def __init__(self, session_id="sid_old", new_session_id="sid_new", active=False, fail=False,
                 chat_id="605864352"):
        self.reset_calls = []
        self.fail = fail
        self.new_session_id = new_session_id
        self.entry = SimpleNamespace(
            session_id=session_id, chat_id=chat_id, chat_type="dm", updated_at=None,
            platform=SimpleNamespace(value="telegram"), last_prompt_tokens=10,
        )
        self.session_store = SimpleNamespace(
            _entries={KEY: self.entry},
            _has_active_processes_safe=lambda key, context: active,
        )

    async def _handle_reset_command(self, event):
        if self.fail:
            raise RuntimeError("boom")
        self.reset_calls.append(event)
        new = SimpleNamespace(session_id=self.new_session_id, chat_id=self.entry.chat_id,
                              chat_type="dm", updated_at=None, platform=self.entry.platform,
                              last_prompt_tokens=0)
        self.session_store._entries[event_key(event)] = new
        return "banner"


def event_key(event):
    # The stand-in source carries the originating chat; its key must resolve to KEY.
    src = event.source
    assert src.platform.value == "telegram" and src.chat_id == "605864352" and src.chat_type == "dm"
    return KEY


def _write_request(path, **over):
    data = {"session_key": KEY, "session_id": "sid_old", "profile_type": "wilhelm",
            "reason": "seuil_cout_wilhelm", "attempts": 1}
    data.update(over)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _run(runner, path):
    return asyncio.run(wsr.consume_rotation_request(runner, path=path))


def test_a_pending_request_goes_through_the_new_funnel_and_is_cleared(tmp_path):
    request = tmp_path / "logs" / "rotation-request.json"
    _write_request(request)
    runner = FakeRunner()

    assert _run(runner, request) == "seuil_cout_wilhelm"
    assert len(runner.reset_calls) == 1
    assert not request.exists(), "request kept after a confirmed rotation"


def test_the_new_session_is_flagged_as_an_auto_reset(tmp_path):
    request = tmp_path / "logs" / "rotation-request.json"
    _write_request(request)
    runner = FakeRunner()

    _run(runner, request)

    new = runner.session_store._entries[KEY]
    assert new.session_id == "sid_new"
    assert (new.was_auto_reset, new.auto_reset_reason, new.reset_had_activity) == (
        True, "seuil_cout_wilhelm", True)


def test_a_failed_funnel_keeps_the_request(tmp_path):
    request = tmp_path / "logs" / "rotation-request.json"
    _write_request(request)
    runner = FakeRunner(fail=True)

    assert _run(runner, request) is None
    assert request.exists(), "request cleared although nothing was rotated"


def test_a_funnel_that_leaves_the_same_session_keeps_the_request(tmp_path):
    request = tmp_path / "logs" / "rotation-request.json"
    _write_request(request)
    runner = FakeRunner(new_session_id="sid_old")

    assert _run(runner, request) is None
    assert request.exists()


def test_background_processes_defer_the_rotation(tmp_path):
    request = tmp_path / "logs" / "rotation-request.json"
    _write_request(request)
    runner = FakeRunner(active=True)

    assert _run(runner, request) is None
    assert runner.reset_calls == [] and request.exists()


def test_a_request_for_a_session_that_already_moved_is_cleared_not_replayed(tmp_path):
    request = tmp_path / "logs" / "rotation-request.json"
    _write_request(request, session_id="sid_gone")
    runner = FakeRunner(session_id="sid_old")

    _run(runner, request)

    assert runner.reset_calls == [], "a stale request rotated a session it never measured"
    assert not request.exists()


def test_no_request_does_nothing(tmp_path):
    runner = FakeRunner()
    assert _run(runner, tmp_path / "absent.json") is None
    assert runner.reset_calls == []


def test_the_guard_can_be_switched_off(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("session_reset:\n  rotation_guard: false\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    assert wsr.rotation_guard_policy() is None


def test_the_guard_is_on_by_default(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("session_reset:\n  mode: both\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    policy = wsr.rotation_guard_policy()
    assert policy is not None and policy.mode == "idle"
