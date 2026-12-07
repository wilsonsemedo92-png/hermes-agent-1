"""Wroom timed session_reset (idle / daily) re-implemented on v0.22."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from gateway import wroom_session_reset as wsr

PARIS = ZoneInfo("Europe/Paris")
VISION_CFG = {"timezone": "Europe/Paris",
              "session_reset": {"mode": "both", "idle_minutes": 1440, "at_hour": 4}}


def P(*a):
    return datetime(*a, tzinfo=PARIS)


def pol(**over):
    cfg = {"timezone": "Europe/Paris", "session_reset": {"mode": "both", "idle_minutes": 1440, "at_hour": 4}}
    cfg["session_reset"].update(over)
    return wsr.policy_from_config(cfg, env={})


# ---------------------------------------------------------------- config parsing

def test_policy_reads_profile_values():
    p = wsr.policy_from_config(VISION_CFG, env={})
    assert (p.mode, p.idle_minutes, p.at_hour, p.timezone, p.notify) == ("both", 1440, 4, "Europe/Paris", True)


def test_policy_root_short_idle_kept():
    p = wsr.policy_from_config({"session_reset": {"mode": "both", "idle_minutes": 240, "at_hour": 4}}, env={})
    assert p.idle_minutes == 240


def test_policy_missing_section_is_none():
    assert wsr.policy_from_config({"timezone": "Europe/Paris"}, env={}).mode == "none"
    assert wsr.policy_from_config({"session_reset": None}, env={}).mode == "none"


def test_policy_nested_gateway_fallback_and_top_level_wins():
    nested = {"gateway": {"session_reset": {"mode": "idle", "idle_minutes": 30}}}
    assert wsr.policy_from_config(nested, env={}).mode == "idle"
    both = {"session_reset": {"mode": "daily"}, **nested}
    assert wsr.policy_from_config(both, env={}).mode == "daily"


def test_policy_env_override_and_bad_values():
    p = wsr.policy_from_config(VISION_CFG, env={"SESSION_IDLE_MINUTES": "5", "SESSION_RESET_HOUR": "6"})
    assert (p.idle_minutes, p.at_hour) == (5, 6)
    bad = wsr.policy_from_config({"session_reset": {"mode": "weird", "at_hour": 99, "idle_minutes": "x"}}, env={})
    assert (bad.mode, bad.at_hour, bad.idle_minutes) == ("none", 4, 1440)


def test_policy_overrides_priority():
    cfg = dict(VISION_CFG, reset_by_type={"group": {"mode": "none"}},
               reset_by_platform={"telegram": {"mode": "idle", "idle_minutes": 10}})
    p = wsr.policy_from_config(cfg, env={})
    assert p.for_session("telegram", "group").mode == "idle"
    assert p.for_session("discord", "group").mode == "none"
    assert p.for_session("discord", "dm").mode == "both"


def test_load_policy_from_file_and_cache(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text("timezone: Europe/Paris\nsession_reset:\n  mode: idle\n  idle_minutes: 2\n")
    assert wsr.load_policy(f).idle_minutes == 2
    assert wsr.load_policy(tmp_path / "absent.yaml").mode == "none"


# ---------------------------------------------------------------- boundaries

def test_idle_after_24h():
    p = pol()
    now = P(2026, 10, 18, 12, 0)
    assert wsr.reset_reason(now - timedelta(hours=24, minutes=1), p, now) == "idle"
    assert wsr.reset_reason(now - timedelta(hours=7), p, now) is None


def test_daily_at_four_paris():
    p = pol()
    now = P(2026, 10, 18, 4, 5)
    assert wsr.reset_reason(P(2026, 10, 18, 3, 50), p, now) == "daily"
    assert wsr.reset_reason(P(2026, 10, 18, 4, 1), p, now) is None


def test_daily_before_hour_uses_yesterday_boundary():
    p = pol()
    now = P(2026, 10, 18, 3, 30)
    assert wsr.reset_reason(P(2026, 10, 17, 5, 0), p, now) is None
    assert wsr.reset_reason(P(2026, 10, 17, 3, 59), p, now) == "daily"


def test_daily_is_paris_not_utc():
    # 05:30 Paris = 03:30 UTC: a UTC-based 04:00 would not have fired yet; Paris 04:00 has.
    p = pol(idle_minutes=100000)
    now = datetime(2026, 10, 18, 3, 30, tzinfo=timezone.utc)
    assert wsr.reset_reason(datetime(2026, 10, 18, 1, 30, tzinfo=timezone.utc), p, now) == "daily"
    assert wsr.reset_reason(datetime(2026, 10, 18, 2, 30, tzinfo=timezone.utc), p, now) is None


def test_naive_host_local_timestamps(monkeypatch):
    import time
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        p = pol(idle_minutes=100000)
        # host-naive UTC 01:59 = 03:59 Paris, before the 04:00 Paris boundary
        assert wsr.reset_reason(datetime(2026, 10, 18, 1, 59), p, datetime(2026, 10, 18, 2, 1)) == "daily"
        assert wsr.reset_reason(datetime(2026, 10, 18, 2, 0, 30), p, datetime(2026, 10, 18, 2, 1)) is None
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_daily_across_dst_end():
    p = pol(idle_minutes=100000)
    now = P(2026, 10, 25, 4, 10)  # DST ends 25 Oct 03:00 Paris
    assert wsr.reset_reason(P(2026, 10, 25, 3, 30), p, now) == "daily"
    assert wsr.reset_reason(P(2026, 10, 25, 4, 5), p, now) is None


def test_modes():
    now = P(2026, 10, 18, 12, 0)
    old = now - timedelta(days=2)
    assert wsr.reset_reason(old, pol(mode="none"), now) is None
    assert wsr.reset_reason(old, pol(mode="idle"), now) == "idle"
    assert wsr.reset_reason(old, pol(mode="daily"), now) == "daily"
    # daily-only: 9 h idle across 04:00 -> daily; idle-only: same gap -> nothing
    gap = P(2026, 10, 18, 3, 0)
    assert wsr.reset_reason(gap, pol(mode="daily"), now) == "daily"
    assert wsr.reset_reason(gap, pol(mode="idle"), now) is None


def test_short_threshold():
    p = pol(mode="idle", idle_minutes=2)
    now = P(2026, 10, 18, 12, 0)
    assert wsr.reset_reason(now - timedelta(minutes=3), p, now) == "idle"
    assert wsr.reset_reason(now - timedelta(minutes=1), p, now) is None


def test_notice_wording():
    assert "inactive for 24h" in wsr.reset_notice("idle", pol())
    assert "inactive for 4h" in wsr.reset_notice("idle", pol(idle_minutes=240))
    assert "inactive for 2m" in wsr.reset_notice("idle", pol(idle_minutes=2))
    assert "daily schedule at 4:00" in wsr.reset_notice("daily", pol())


# ---------------------------------------------------------------- native /new funnel

class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append((chat_id, text))


class FakeRunner:
    def __init__(self, entry, active=False, fail=False):
        self.adapter = FakeAdapter()
        self.reset_calls = []
        self.fail = fail
        self.session_store = SimpleNamespace(
            _entries={"k": entry},
            _has_active_processes_safe=lambda key, context: active,
        )

    async def _handle_reset_command(self, event):
        if self.fail:
            raise RuntimeError("boom")
        assert event.get_command_args() == ""
        self.reset_calls.append(event.source)
        self.session_store._entries["k"] = SimpleNamespace(
            session_id="new", was_auto_reset=False, auto_reset_reason=None, reset_had_activity=False)
        return "banner"

    def _delivery_adapter_for(self, source):
        return self.adapter

    def _thread_metadata_for_source(self, source):
        return None


def _entry(updated_at, tokens=10):
    return SimpleNamespace(session_id="old", updated_at=updated_at, last_prompt_tokens=tokens,
                           platform=SimpleNamespace(value="telegram"), chat_type="dm")


SRC = SimpleNamespace(chat_id="42", platform=SimpleNamespace(value="telegram"))
NOW = P(2026, 10, 18, 12, 0)


def _run(runner, policy=None):
    return asyncio.run(wsr.maybe_timed_reset(runner, SRC, "k", policy_loader=lambda: policy or pol(), now=NOW))


def test_due_session_goes_through_native_new_and_is_flagged():
    r = FakeRunner(_entry(NOW - timedelta(days=2)))
    assert _run(r) == "idle"
    assert r.reset_calls == [SRC]
    new = r.session_store._entries["k"]
    assert (new.was_auto_reset, new.auto_reset_reason, new.reset_had_activity) == (True, "idle", True)
    assert len(r.adapter.sent) == 1 and "Session automatically reset" in r.adapter.sent[0][1]


def test_not_due_is_untouched():
    r = FakeRunner(_entry(NOW - timedelta(minutes=5)))
    assert _run(r) is None and r.reset_calls == [] and r.adapter.sent == []


def test_active_background_processes_block_reset():
    r = FakeRunner(_entry(NOW - timedelta(days=2)), active=True)
    assert _run(r) is None and r.reset_calls == []


def test_no_notice_without_activity_or_when_disabled():
    r = FakeRunner(_entry(NOW - timedelta(days=2), tokens=0))
    assert _run(r) == "idle" and r.adapter.sent == []
    r2 = FakeRunner(_entry(NOW - timedelta(days=2)))
    assert _run(r2, pol(notify=False)) == "idle" and r2.adapter.sent == []


def test_mode_none_and_missing_entry():
    r = FakeRunner(_entry(NOW - timedelta(days=2)))
    assert _run(r, pol(mode="none")) is None and r.reset_calls == []
    r.session_store._entries.clear()
    assert _run(r) is None


def test_failure_never_blocks_the_message():
    r = FakeRunner(_entry(NOW - timedelta(days=2)), fail=True)
    assert _run(r) is None


def test_context_notes_registered():
    from gateway.run import _AUTO_RESET_CONTEXT_NOTES
    assert {"idle", "daily", "suspended"} <= set(_AUTO_RESET_CONTEXT_NOTES)


def test_startup_summary_is_read_only():
    import threading
    entries = {"a": _entry(NOW - timedelta(days=2)), "b": _entry(NOW - timedelta(minutes=1))}
    store = SimpleNamespace(_lock=threading.Lock(), _entries=entries, _ensure_loaded_locked=lambda: None)
    assert wsr.log_startup_summary(store, policy_loader=pol, now=NOW) == (1, 2)
    assert entries["a"].session_id == "old"
    assert wsr.log_startup_summary(object(), policy_loader=pol, now=NOW) is None


# ---------------------------------------------------------------- native /new stand-in contract

def test_reset_stand_in_accepts_interrupt_and_stays_usable():
    """The native /new handler starts with ``event.accept_interrupt()`` (slash_commands_session).

    _ResetCommandEvent lacked it, so every timed reset raised AttributeError and the session was
    kept instead of rotated. The stand-in must answer that call and stay a working /new event.
    """
    ev = wsr._ResetCommandEvent(SRC)
    assert ev.accept_interrupt() is None
    assert ev.get_command() == "new"
    assert ev.get_command_args() == ""
    assert ev.source is SRC
