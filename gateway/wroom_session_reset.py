"""Wroom: timed session reset (idle / daily), re-implemented for v0.22.

Upstream v0.22 retired the core ``session_reset`` timers (commit 1d5d059410).
Wroom relies on the v0.20.6 behaviour, so this module restores it in Wroom
code, lazily: on the first *user* inbound message past a boundary, the
session is rotated through the native ``/new`` funnel
(``GatewayRunner._handle_reset_command``) — no direct database writes.

Semantics (same as v0.20.6 ``SessionStore._is_session_expired``):
  * ``mode``: none | idle | daily | both  (default ``none``)
  * idle  : now > updated_at + idle_minutes            (default 1440)
  * daily : updated_at < last boundary at ``at_hour``:00 (default 4)
  * a session with active background processes never resets.
Settings are read from the profile's ``config.yaml`` ``session_reset``
section (top level, else ``gateway.session_reset``); ``SESSION_IDLE_MINUTES``
/ ``SESSION_RESET_HOUR`` process env vars override, as in v0.20.6.
Wall-clock is evaluated in the config ``timezone`` (Wroom: Europe/Paris),
so the daily boundary is 04:00 Paris even though the host clock is UTC.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("gateway.wroom_session_reset")

_VALID_MODES = {"none", "idle", "daily", "both"}

AUTO_RESET_CONTEXT_NOTES = {
    "daily": "[System note: The user's session was automatically reset by the daily schedule. This is a fresh conversation with no prior context.]",
    "idle": "[System note: The user's previous session expired due to inactivity. This is a fresh conversation with no prior context.]",
}


@dataclass(frozen=True)
class WroomResetPolicy:
    mode: str = "none"
    at_hour: int = 4
    idle_minutes: int = 1440
    notify: bool = True
    notify_exclude_platforms: tuple = ("api_server", "webhook")
    timezone: Optional[str] = None
    by_type: dict = field(default_factory=dict)
    by_platform: dict = field(default_factory=dict)

    def for_session(self, platform: Optional[str], chat_type: Optional[str]) -> "WroomResetPolicy":
        """Priority: platform override > chat-type override > default (v0.20.6 order)."""
        if platform and platform in self.by_platform:
            return self.by_platform[platform]
        if chat_type and chat_type in self.by_type:
            return self.by_type[chat_type]
        return self


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _policy_from_section(data: Any, tz: Optional[str], env: Optional[dict] = None) -> WroomResetPolicy:
    data = data if isinstance(data, dict) else {}
    mode = str(data.get("mode") or "none").strip().lower()
    if mode not in _VALID_MODES:
        logger.warning("Wroom session_reset: unknown mode %r, treating as 'none'", mode)
        mode = "none"
    at_hour = _as_int(data.get("at_hour"), 4)
    idle_minutes = _as_int(data.get("idle_minutes"), 1440)
    if env is not None:
        if env.get("SESSION_IDLE_MINUTES"):
            idle_minutes = _as_int(env["SESSION_IDLE_MINUTES"], idle_minutes)
        if env.get("SESSION_RESET_HOUR"):
            at_hour = _as_int(env["SESSION_RESET_HOUR"], at_hour)
    if not 0 <= at_hour <= 23:
        at_hour = 4
    if idle_minutes <= 0:
        idle_minutes = 1440
    exclude = data.get("notify_exclude_platforms")
    return WroomResetPolicy(
        mode=mode, at_hour=at_hour, idle_minutes=idle_minutes,
        notify=_as_bool(data.get("notify"), True),
        notify_exclude_platforms=tuple(exclude) if isinstance(exclude, (list, tuple)) else ("api_server", "webhook"),
        timezone=tz,
    )


def policy_from_config(cfg: Any, env: Optional[dict] = None) -> WroomResetPolicy:
    """Build the policy from a parsed config.yaml mapping."""
    cfg = cfg if isinstance(cfg, dict) else {}
    gw = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
    section = cfg["session_reset"] if "session_reset" in cfg else gw.get("session_reset")
    tz = cfg.get("timezone") or None
    base = _policy_from_section(section, tz, env)
    by_type = {k: _policy_from_section(v, tz, env) for k, v in (cfg.get("reset_by_type") or {}).items()
               if isinstance(v, dict)}
    by_platform = {k: _policy_from_section(v, tz, env) for k, v in (cfg.get("reset_by_platform") or {}).items()
                   if isinstance(v, dict)}
    return WroomResetPolicy(**{**base.__dict__, "by_type": by_type, "by_platform": by_platform})


_cache: dict[str, tuple[float, WroomResetPolicy]] = {}


def load_policy(config_path: Optional[Path] = None) -> WroomResetPolicy:
    """Read (mtime-cached) ``session_reset`` from the profile's config.yaml."""
    if config_path is None:
        from hermes_constants import get_hermes_home
        config_path = get_hermes_home() / "config.yaml"
    key = str(config_path)
    try:
        mtime = config_path.stat().st_mtime
    except OSError:
        return WroomResetPolicy()
    hit = _cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    import hermes_yaml as yaml  # Wroom v0.23: PyYAML dropped upstream (ruamel shim)
    try:
        cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.warning("Wroom session_reset: cannot read %s (%s); reset disabled", config_path, exc)
        return WroomResetPolicy()
    policy = policy_from_config(cfg, env=dict(os.environ))
    _cache[key] = (mtime, policy)
    return policy


def _zone(name: Optional[str]) -> Optional[tzinfo]:
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name))
    except Exception:
        logger.warning("Wroom session_reset: unknown timezone %r, using host local time", name)
        return None


def _localize(dt: datetime, zone: Optional[tzinfo]) -> datetime:
    """Naive datetimes are host-local (SessionEntry convention); convert into *zone*."""
    if zone is None:
        return dt if dt.tzinfo is None else dt.astimezone().replace(tzinfo=None)
    return dt.astimezone(zone)


def reset_reason(updated_at: datetime, policy: WroomResetPolicy, now: Optional[datetime] = None) -> Optional[str]:
    """Return ``"idle"``, ``"daily"`` or None — v0.20.6 order (idle checked first)."""
    if policy.mode == "none" or updated_at is None:
        return None
    zone = _zone(policy.timezone)
    now = _localize(now if now is not None else datetime.now().astimezone(), zone)
    last = _localize(updated_at, zone)
    if policy.mode in {"idle", "both"}:
        if now > last + timedelta(minutes=policy.idle_minutes):
            return "idle"
    if policy.mode in {"daily", "both"}:
        boundary = now.replace(hour=policy.at_hour, minute=0, second=0, microsecond=0)
        if now.hour < policy.at_hour:
            boundary -= timedelta(days=1)
            if zone is not None:  # re-anchor at_hour across a DST change
                boundary = boundary.replace(hour=policy.at_hour)
        if last < boundary:
            return "daily"
    return None


def reset_notice(reason: str, policy: WroomResetPolicy) -> str:
    """User-facing notice, same wording as v0.20.6."""
    if reason == "daily":
        reason_text = f"daily schedule at {policy.at_hour}:00"
    else:
        hours, mins = divmod(policy.idle_minutes, 60)
        duration = f"{hours}h" if not mins else (f"{hours}h {mins}m" if hours else f"{mins}m")
        reason_text = f"inactive for {duration}"
    return (
        f"◐ Session automatically reset ({reason_text}). Conversation history cleared.\n"
        f"Use /resume to browse and restore a previous session.\n"
        f"Adjust reset timing in config.yaml under session_reset."
    )


class _ResetCommandEvent:
    """Minimal stand-in for a bare ``/new`` (no title) fed to the native handler."""

    def __init__(self, source: Any) -> None:
        self.source = source
        self.text = "/new"

    def get_command_args(self) -> str:
        return ""

    def get_command(self) -> str:
        return "new"


async def maybe_timed_reset(runner: Any, source: Any, session_key: str, *,
                            policy_loader: Callable[[], WroomResetPolicy] = load_policy,
                            now: Optional[datetime] = None) -> Optional[str]:
    """If the routed session is past its idle/daily boundary, rotate it via the native /new
    funnel and flag the fresh entry as auto-reset. Returns the reason, or None. Never raises."""
    try:
        store = getattr(runner, "session_store", None)
        entries = getattr(store, "_entries", None)
        if store is None or entries is None:
            return None
        entry = entries.get(session_key)
        if entry is None:
            return None
        platform = getattr(getattr(entry, "platform", None), "value", None) or (
            getattr(getattr(source, "platform", None), "value", None))
        policy = policy_loader().for_session(platform, getattr(entry, "chat_type", None))
        reason = reset_reason(getattr(entry, "updated_at", None), policy, now)
        if reason is None:
            return None
        guard = getattr(store, "_has_active_processes_safe", None)
        if callable(guard) and guard(session_key, context="wroom_session_reset"):
            logger.info("Wroom session_reset: %s due for %s but background processes active; kept",
                        reason, session_key)
            return None
        had_activity = (getattr(entry, "last_prompt_tokens", 0) or 0) > 0
        old_sid = getattr(entry, "session_id", None)
        await runner._handle_reset_command(_ResetCommandEvent(source))
        new_entry = entries.get(session_key)
        if new_entry is not None:
            new_entry.was_auto_reset = True
            new_entry.auto_reset_reason = reason
            new_entry.reset_had_activity = had_activity
        logger.info(
            "Wroom session_reset: %s reset for %s (mode=%s idle_minutes=%s at_hour=%s tz=%s) %s -> %s",
            reason, session_key, policy.mode, policy.idle_minutes, policy.at_hour, policy.timezone,
            old_sid, getattr(new_entry, "session_id", None),
        )
        if policy.notify and had_activity and (platform or "") not in policy.notify_exclude_platforms:
            try:
                adapter = runner._delivery_adapter_for(source)
                if adapter:
                    await adapter.send(source.chat_id, reset_notice(reason, policy),
                                       metadata=runner._thread_metadata_for_source(source))
            except Exception as exc:
                logger.debug("Wroom session_reset notice failed (non-fatal): %s", exc)
        return reason
    except Exception as exc:
        logger.warning("Wroom session_reset check failed for %s (message kept): %s", session_key, exc)
        return None


def log_startup_summary(store: Any, policy_loader: Callable[[], WroomResetPolicy] = load_policy,
                        now: Optional[datetime] = None) -> Optional[tuple[int, int]]:
    """Read-only startup log: active policy and how many routed sessions are already past their
    boundary (they will rotate on their next user message). Never writes, never raises."""
    try:
        policy = policy_loader()
        with store._lock:
            store._ensure_loaded_locked()
            entries = list(store._entries.values())
        due = sum(1 for e in entries if reset_reason(
            getattr(e, "updated_at", None),
            policy.for_session(getattr(getattr(e, "platform", None), "value", None), getattr(e, "chat_type", None)),
            now) is not None)
        logger.info(
            "Wroom session_reset active: mode=%s idle_minutes=%s at_hour=%s tz=%s; %d/%d routed sessions "
            "past their boundary (reset on next user message)",
            policy.mode, policy.idle_minutes, policy.at_hour, policy.timezone, due, len(entries),
        )
        return due, len(entries)
    except Exception as exc:
        logger.warning("Wroom session_reset startup summary failed: %s", exc)
        return None
