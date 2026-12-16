from agent.turn_replay_guard import REPLAY_REFUSED_CONTENT, canonical_args, is_uncertain_replay, uncertain_effect_calls


def _call(identifier="a", name="write_file", arguments='{"path":"x","content":"y"}'):
    return {"id": identifier, "function": {"name": name, "arguments": arguments}}


def test_refuses_same_effectful_call_after_unknown_result():
    messages = [{"role": "assistant", "tool_calls": [_call()]}, {"role": "tool", "tool_call_id": "a", "effect_disposition": "unknown"}]
    assert is_uncertain_replay(_call("b"), messages, 0)
    assert "Non rejoué" in REPLAY_REFUSED_CONTENT


def test_known_or_readonly_results_do_not_refuse():
    success = [{"role": "assistant", "tool_calls": [_call()]}, {"role": "tool", "tool_call_id": "a"}]
    readonly = [{"role": "assistant", "tool_calls": [_call(name="read_file")]}, {"role": "tool", "tool_call_id": "a", "effect_disposition": "unknown"}]
    assert not is_uncertain_replay(_call("b"), success, 0)
    assert not is_uncertain_replay(_call("b", name="read_file"), readonly, 0)
    assert not uncertain_effect_calls([], 0)


def test_arguments_are_canonicalized():
    messages = [{"role": "assistant", "tool_calls": [_call(arguments='{"b":2,"a":1}')]}, {"role": "tool", "tool_call_id": "a", "effect_disposition": "unknown"}]
    assert canonical_args('{"a":1,"b":2}') == canonical_args('{"b":2,"a":1}')
    assert is_uncertain_replay(_call("b", arguments='{"a":1,"b":2}'), messages, 0)


def test_unknown_result_does_not_block_a_different_call():
    messages = [{"role": "assistant", "tool_calls": [_call()]}, {"role": "tool", "tool_call_id": "a", "effect_disposition": "unknown"}]
    assert not is_uncertain_replay(_call("b", arguments='{"path":"other","content":"y"}'), messages, 0)


def test_none_effect_disposition_after_blocking_does_not_refuse():
    messages = [{"role": "assistant", "tool_calls": [_call()]}, {"role": "tool", "tool_call_id": "a", "effect_disposition": "none"}]
    assert not is_uncertain_replay(_call("b"), messages, 0)


def test_since_index_limits_the_uncertain_call_window():
    messages = [{"role": "assistant", "tool_calls": [_call()]}, {"role": "tool", "tool_call_id": "a", "effect_disposition": "unknown"}, {"role": "user", "content": "next"}]
    assert not is_uncertain_replay(_call("b"), messages, 2)
