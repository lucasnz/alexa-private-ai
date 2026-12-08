from conftest import FakeContext, make_event, speech


def test_launch_new_and_returning(load_handler, table):
    lf = load_handler()
    assert "Welcome to my agent" in speech(lf.lambda_handler(make_event(request_type="LaunchRequest"), None))
    lf.lambda_handler(make_event("ChatIntent", "hi"), None)
    assert "Welcome back" in speech(lf.lambda_handler(make_event(request_type="LaunchRequest"), None))


def test_chat_round_trip_and_storage(load_handler, table, fake_llm):
    lf = load_handler()
    resp = lf.lambda_handler(make_event("ChatIntent", "capital of France"), None)
    assert speech(resp) == "<speak>Paris is the capital of France.</speak>"
    assert resp["response"]["shouldEndSession"] is False

    sent = fake_llm.last["body"]["messages"]
    assert sent[0]["role"] == "system"
    assert sent[-1] == {"role": "user", "content": "capital of France"}
    stored = table.items["amzn1.ask.account.A"]["history"]
    assert [m["role"] for m in stored] == ["user", "assistant"]   # system prompt not persisted


def test_follow_up_includes_previous_turns(load_handler, fake_llm):
    lf = load_handler()
    lf.lambda_handler(make_event("ChatIntent", "capital of France"), None)
    lf.lambda_handler(make_event("ChatIntent", "and its population"), None)
    contents = [m["content"] for m in fake_llm.last["body"]["messages"]]
    assert "capital of France" in contents and "and its population" in contents


def test_users_do_not_share_context(load_handler, fake_llm):
    lf = load_handler()
    lf.lambda_handler(make_event("ChatIntent", "secret A", user_id="acct-A"), None)
    lf.lambda_handler(make_event("ChatIntent", "question B", user_id="acct-B"), None)
    contents = [m["content"] for m in fake_llm.last["body"]["messages"]]
    assert "secret A" not in contents


def test_household_members_separated_by_person_id(load_handler, table, fake_llm):
    lf = load_handler()
    lf.lambda_handler(make_event("ChatIntent", "from Alice", person_id="alice"), None)
    lf.lambda_handler(make_event("ChatIntent", "from Bob", person_id="bob"), None)
    assert "from Alice" not in [m["content"] for m in fake_llm.last["body"]["messages"]]
    assert set(table.items) == {"amzn1.ask.account.A#alice", "amzn1.ask.account.A#bob"}


def test_person_id_ignored_when_disabled(load_handler, table):
    lf = load_handler(PER_PERSON_HISTORY="false")
    lf.lambda_handler(make_event("ChatIntent", "hi", person_id="alice"), None)
    assert set(table.items) == {"amzn1.ask.account.A"}


def test_history_trimmed(load_handler, table):
    lf = load_handler(MAX_HISTORY="2")
    for i in range(5):
        lf.lambda_handler(make_event("ChatIntent", f"q{i}"), None)
    history = table.items["amzn1.ask.account.A"]["history"]
    assert len(history) == 4 and history[0]["content"] == "q3"


def test_repeat(load_handler):
    lf = load_handler()
    assert "nothing to repeat" in speech(lf.lambda_handler(make_event("AMAZON.RepeatIntent"), None))
    lf.lambda_handler(make_event("ChatIntent", "q"), None)
    assert "Paris" in speech(lf.lambda_handler(make_event("AMAZON.RepeatIntent"), None))


def test_stop_keeps_history_clear_removes_it(load_handler, table):
    lf = load_handler()
    lf.lambda_handler(make_event("ChatIntent", "q"), None)
    resp = lf.lambda_handler(make_event("AMAZON.StopIntent"), None)
    assert resp["response"]["shouldEndSession"] is True and table.items
    lf.lambda_handler(make_event("ClearHistoryIntent"), None)
    assert not table.items


def test_empty_slot_delegates(load_handler):
    lf = load_handler()
    event = make_event("ChatIntent")
    event["request"]["dialogState"] = "STARTED"
    assert lf.lambda_handler(event, None)["response"]["directives"] == [{"type": "Dialog.Delegate"}]


def test_backend_error_is_spoken_and_not_stored(load_handler, table, fake_llm):
    lf = load_handler()
    fake_llm.status = 401
    resp = lf.lambda_handler(make_event("ChatIntent", "q"), None)
    assert "credentials" in speech(resp) and not table.items


def test_ssml_is_escaped_and_markdown_removed(load_handler, fake_llm):
    lf = load_handler()
    fake_llm.reply = "**Fish & chips** <cheap>"
    assert speech(lf.lambda_handler(make_event("ChatIntent", "q"), None)) == \
        "<speak>Fish &amp; chips &lt;cheap&gt;</speak>"


def test_skill_id_check(load_handler):
    lf = load_handler(ALEXA_SKILL_ID="amzn1.ask.skill.X")
    lf.lambda_handler(make_event("AMAZON.HelpIntent"), None)
    import pytest
    with pytest.raises(ValueError):
        lf.lambda_handler(make_event("AMAZON.HelpIntent", app_id="amzn1.ask.skill.OTHER"), None)


def test_raw_event_and_user_id_not_logged(load_handler, capsys):
    lf = load_handler()
    lf.lambda_handler(make_event("ChatIntent", "my private question"), None)
    out = capsys.readouterr().out
    assert "my private question" not in out and "amzn1.ask.account.A" not in out
    assert lf._log_id("amzn1.ask.account.A") in out


def test_llm_timeout_respects_remaining_lambda_time(load_handler):
    lf = load_handler(AI_TIMEOUT_SECONDS="7")
    assert lf._llm_timeout(None) is None
    assert lf._llm_timeout(FakeContext(10_000)) == 7
    assert lf._llm_timeout(FakeContext(4_000)) == 3
    assert lf._llm_timeout(FakeContext(500)) == 1.0
