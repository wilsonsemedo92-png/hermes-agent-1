"""``rotation-session-confirm.py`` never says "rotation effectuée" without a changed session id.

The measured failure was a guard logging 29 successful rotations for one session that never moved.
The confirmation script is the only writer of that line, and it must be impossible for it to say
so from the request file alone.
"""

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

SCRIPT = Path.home() / ".hermes" / "scripts" / "rotation-session-confirm.py"

pytestmark = pytest.mark.allow_real_home_io


@pytest.fixture
def mod(tmp_path):
    if not SCRIPT.exists():
        pytest.skip("confirmation script not installed")
    local = tmp_path / "rotation_confirm.py"
    local.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("rotation_confirm", local)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def env(mod, tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE gateway_routing (session_key TEXT PRIMARY KEY, entry_json TEXT, updated_at INTEGER)")
    con.commit()
    con.close()
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(mod, "DB", db)
    monkeypatch.setattr(mod, "JOURNAL", logs / "rotation-session.log")
    monkeypatch.setattr(mod, "REQUEST", logs / "rotation-request.json")
    monkeypatch.setattr(mod, "STATE", logs / "rotation-attente.json")

    def route(sid):
        con = sqlite3.connect(db)
        con.execute("DELETE FROM gateway_routing")
        con.execute("INSERT INTO gateway_routing VALUES (?, ?, 0)",
                    ("agent:main:telegram:dm:605864352", json.dumps({"session_id": sid})))
        con.commit()
        con.close()

    def request(sid, attempts=1):
        mod.REQUEST.write_text(json.dumps({"session_key": "agent:main:telegram:dm:605864352",
                                           "session_id": sid, "attempts": attempts}), encoding="utf-8")
    return route, request


def _log_text(mod):
    return mod.JOURNAL.read_text() if mod.JOURNAL.exists() else ""


def test_a_changed_session_is_the_only_thing_that_confirms(mod, env):
    route, request = env
    request("sid_old")
    route("sid_new")

    assert mod.main() == 0
    assert "rotation effectuée" in _log_text(mod)
    assert "sid_old -> sid_new" in _log_text(mod)


def test_the_same_session_still_routed_never_confirms(mod, env, capsys):
    route, request = env
    request("sid_old")
    route("sid_old")

    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "rotation effectuée" not in _log_text(mod)
    assert "en attente" in out


def test_waiting_is_silent_until_the_guard_gives_up(mod, env):
    route, request = env
    route("sid_old")

    request("sid_old", attempts=1)
    assert mod.main() == 0
    assert "rotation NON effectuée" not in _log_text(mod)  # waiting is normal, no alarm

    request("sid_old", attempts=4)  # the guard itself gives up at 4
    assert mod.main() == 2
    assert "rotation NON effectuée" in _log_text(mod)


def test_no_request_says_nothing(mod, env):
    route, _ = env
    route("sid_old")

    assert mod.main() == 0
    assert _log_text(mod) == ""
