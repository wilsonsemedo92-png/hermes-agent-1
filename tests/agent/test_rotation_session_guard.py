"""The rotation guard must not write the routing index the gateway owns in memory.

Measured 05/12→07/12: ``rotation-session-wilhelm.py`` rewrote ``gateway_routing`` with
``session_id = None`` 29 times for the same session and every message after went to that same
session — because the gateway holds the index in memory (``SessionStore._entries``) and rewrites
the row from its copy on the next save. The guard now only measures and writes a request file;
the gateway consumes it through its own ``/new`` funnel, and this test checks the two properties
that make that safe.
"""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

# The guard lives in the live home, not this repo: reading it is the point of the test.
SCRIPT = Path.home() / ".hermes" / "scripts" / "rotation-session-wilhelm.py"

pytestmark = pytest.mark.allow_real_home_io


@pytest.fixture
def mod(tmp_path, monkeypatch):
    if not SCRIPT.exists():
        pytest.skip("rotation script not installed")
    source = SCRIPT.read_text(encoding="utf-8")  # reads the installed guard, writes nothing
    local = tmp_path / "rotation_watch.py"
    local.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("rotation_watch", local)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _make_db(path: Path, sid: str, tokens: int, messages: int) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE gateway_routing (session_key TEXT PRIMARY KEY, entry_json TEXT NOT NULL, updated_at INTEGER)")
    con.execute("CREATE TABLE session_model_usage (session_id TEXT, input_tokens INTEGER)")
    con.execute("CREATE TABLE messages (session_id TEXT, active INTEGER, compacted INTEGER)")
    con.execute(
        "INSERT INTO gateway_routing VALUES (?, ?, ?)",
        ("agent:main:telegram:dm:605864352", json.dumps({"session_id": sid}), 1),
    )
    con.execute("INSERT INTO session_model_usage VALUES (?, ?)", (sid, tokens))
    for _ in range(messages):
        con.execute("INSERT INTO messages VALUES (?, 1, 0)", (sid,))
    con.commit()
    con.close()


def _routing_row(db: Path):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    row = con.execute("SELECT entry_json FROM gateway_routing").fetchone()
    con.close()
    return json.loads(row[0])


def test_a_due_rotation_never_touches_the_routing_row_and_requests_the_reset(mod, tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _make_db(db, "sid_old", tokens=10**9, messages=10**4)
    before = _routing_row(db)
    request = tmp_path / "logs" / "rotation-request.json"
    monkeypatch.setattr(mod, "DB", db)
    monkeypatch.setattr(mod, "JOURNAL", tmp_path / "logs" / "rotation-session.log")
    monkeypatch.setattr(mod, "NOTE", tmp_path / "logs" / "rotation-etat.md")
    monkeypatch.setattr(mod, "REQUEST", request)
    monkeypatch.setenv("WROOM_ROTATE_TOKENS", "1000")
    monkeypatch.setenv("WROOM_ROTATE_MSG", "10")

    rc = mod.main()

    assert _routing_row(db) == before, "the guard rewrote the gateway-owned routing row"
    payload = json.loads(request.read_text(encoding="utf-8"))
    assert payload["session_key"] == "agent:main:telegram:dm:605864352"
    assert payload["reason"] == "seuil_cout_wilhelm"
    assert payload["attempts"] == 1
    assert rc == 10
    log = (tmp_path / "logs" / "rotation-session.log").read_text()
    assert "rotation demandée" in log and "rotation effectuée" not in log


def test_a_request_is_not_re_addressed_to_a_session_that_already_changed(mod, tmp_path, monkeypatch):
    """The previous request named a session that is gone: it is cleared, never retargeted."""
    db = tmp_path / "state.db"
    _make_db(db, "sid_new", tokens=10**9, messages=10**4)
    request = tmp_path / "logs" / "rotation-request.json"
    request.parent.mkdir(parents=True)
    request.write_text(json.dumps({"session_id": "sid_old", "session_key": "k", "attempts": 1}), encoding="utf-8")
    monkeypatch.setattr(mod, "DB", db)
    monkeypatch.setattr(mod, "JOURNAL", tmp_path / "logs" / "rotation-session.log")
    monkeypatch.setattr(mod, "NOTE", tmp_path / "logs" / "rotation-etat.md")
    monkeypatch.setattr(mod, "REQUEST", request)
    monkeypatch.setenv("WROOM_ROTATE_TOKENS", "1000")
    monkeypatch.setenv("WROOM_ROTATE_MSG", "10")

    mod.main()

    payload = json.loads(request.read_text(encoding="utf-8"))
    assert payload["session_id"] == "sid_new", "the guard retargeted instead of starting a fresh request"
    assert payload["attempts"] == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
