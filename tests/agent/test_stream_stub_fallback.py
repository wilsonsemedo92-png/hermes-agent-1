from types import SimpleNamespace

from agent.turn_retry_state import TurnRetryState
from agent.turn_truncation import _stub_stream_fallback
from hermes_constants import PARTIAL_STREAM_STUB_ID


def _state(clean_eof=False, fallback=True, stub_continuations=1):
    agent = SimpleNamespace(
        _try_activate_fallback=lambda **kwargs: fallback,
        _get_messages_up_to_last_assistant=lambda messages: messages,
        _session_messages=None,
        _vprint=lambda *args, **kwargs: None,
        log_prefix="",
    )
    return SimpleNamespace(
        agent=agent, response=SimpleNamespace(id=PARTIAL_STREAM_STUB_ID, _clean_eof=clean_eof),
        stub_continuations=stub_continuations, messages=[{"role": "user", "content": "x"}],
        truncated_response_parts=[], length_continue_retries=2, retry_count=1,
        compression_attempts=1, done=lambda action: action,
        is_stub=True,
    )


def test_second_unclean_stub_activates_fallback(monkeypatch):
    monkeypatch.setattr("agent.conversation_loop._arm_fallback_restart", lambda *args: None)
    retry = TurnRetryState()
    assert _stub_stream_fallback(_state(), retry) == "break"
    assert retry.restart_with_rebuilt_messages is True


def test_clean_eof_does_not_activate_fallback():
    assert _stub_stream_fallback(_state(clean_eof=True, stub_continuations=5), TurnRetryState()) is None


def test_first_unclean_stub_gets_its_grace_continuation():
    assert _stub_stream_fallback(_state(stub_continuations=0), TurnRetryState()) is None


def test_no_fallback_chain_leaves_the_retry_state_unchanged():
    retry = TurnRetryState()
    assert _stub_stream_fallback(_state(fallback=False), retry) is None
    assert retry.restart_with_rebuilt_messages is False
