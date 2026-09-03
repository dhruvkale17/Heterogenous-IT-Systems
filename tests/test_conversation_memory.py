"""A conversation outlives a single task.

Every prompt used to build its message list from scratch, so "apply for leave
on the 3rd, reason doc appointment" followed by "now add it to my calendar"
were two unrelated runs: the second had never heard of the first, could not
resolve "it", and asked for every detail again. The turn counter and the token
meter restarting on each prompt were the same fact showing through.

What carries is a digest - one user message and one answer per previous task -
plus every word the human actually typed, which the grounding gate needs
separately. What does NOT carry is the transcript: tool results are most of the
bulk and least of the value, and an assistant message holding tool_calls is
only valid beside the tool messages answering it, so trimming a replay can
hand the provider a broken pair.
"""

import json
from pathlib import Path

import pytest

from agent.events import EventEmitter
from agent.loop import AgentLoop
from agent.mcp_client import McpToolClient
from mcp.server.mcpserver import MCPServer

from tests.test_mcp_architecture import FakePage, ScriptedLLM, tool_call

SCRATCH = Path(__file__).parent / "_scratch"


def make_loop(client, script):
    async def ask(q):
        return "yes"

    return AgentLoop(
        page=FakePage(),
        emitter=EventEmitter("conversation-test", SCRATCH / "traces"),
        ask_user=ask,
        user_name="Alice Chen",
        user_role="employee",
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url="http://calendar.invalid",
        llm=ScriptedLLM(script),
        mcp_client=client,
    )


async def _client():
    server = MCPServer(name="leave-management")

    @server.tool()
    async def read_balances() -> dict:
        """Read leave balances."""
        return {"ok": True, "balances": []}

    client = McpToolClient()
    await client.connect_in_process("leave-management", server)
    return client


def _roles(loop):
    return [m["role"] for m in loop.last_messages]


@pytest.mark.asyncio
async def test_a_task_with_no_history_looks_exactly_as_it_always_did():
    client = await _client()
    try:
        loop = make_loop(client, [tool_call("c1", "finish", {"summary": "Done."})])
        await loop.run("show my balances")

        assert _roles(loop)[:2] == ["system", "user"]
        assert loop.last_messages[1]["content"] == "show my balances"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_prior_exchanges_are_placed_between_the_system_prompt_and_the_task():
    """Order matters: the system prompt carries today's date anchors and has
    to stay first, and the new task has to be the last thing the model reads."""
    client = await _client()
    try:
        history = [
            {"role": "user", "content": "apply for leave on the 3rd, doc appointment"},
            {"role": "assistant", "content": "Leave request #568 submitted."},
        ]
        loop = make_loop(client, [tool_call("c1", "finish", {"summary": "Done."})])
        await loop.run("now add it to my calendar", history=history)

        assert _roles(loop)[:4] == ["system", "user", "assistant", "user"]
        assert loop.last_messages[1]["content"] == history[0]["content"]
        assert loop.last_messages[2]["content"] == "Leave request #568 submitted."
        assert loop.last_messages[3]["content"] == "now add it to my calendar"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_system_prompt_is_rebuilt_not_carried():
    """A conversation that crosses midnight must not keep yesterday's date
    anchors, so history never contains a system message."""
    client = await _client()
    try:
        history = [
            {"role": "system", "content": "STALE ANCHORS FROM YESTERDAY"},
            {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "done"},
        ]
        loop = make_loop(client, [tool_call("c1", "finish", {"summary": "Done."})])
        await loop.run("today's task", history=history)

        systems = [m for m in loop.last_messages if m["role"] == "system"]
        assert loop.last_messages[0]["role"] == "system"
        assert "STALE ANCHORS" not in loop.last_messages[0]["content"]
        # A stale one smuggled in via history is a caller bug, not this
        # function's to police - but the freshly built one must come first.
        assert systems[0] is loop.last_messages[0]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_words_from_an_earlier_task_still_count_as_the_users_own():
    """The point of carrying user_texts separately. "doc appointment" was said
    one task ago; the grounding gate (BUG-015) must not call it invented when
    the follow-up reuses it."""
    from agent.loop import _reason_is_grounded

    client = await _client()
    try:
        loop = make_loop(client, [tool_call("c1", "finish", {"summary": "Done."})])
        await loop.run(
            "now add it to my calendar",
            prior_user_texts=["apply for leave on the 3rd, reason doc appointment"],
        )

        assert _reason_is_grounded("doc appointment", loop.user_texts)
        assert loop.user_texts[-1] == "now add it to my calendar"
        # Still not a licence to invent something nobody ever said.
        assert not _reason_is_grounded("family wedding in Lisbon", loop.user_texts)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_weekday_check_still_reads_only_the_newest_message():
    """last_user_text is a view onto the end of user_texts (BUG-012). Seeding
    older turns in front of it must not change which text that is."""
    client = await _client()
    try:
        loop = make_loop(client, [tool_call("c1", "finish", {"summary": "Done."})])
        await loop.run("book next friday", prior_user_texts=["something about monday"])

        assert loop.last_user_text == "book next friday"
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# The connection, which is what actually outlives a task
# ---------------------------------------------------------------------------


def _session(tmp_path=None):
    """A fresh Conversation, not the module-level one, so tests do not read or
    write the real persisted file."""
    import agent.server as srv

    c = srv.Conversation.__new__(srv.Conversation)
    c.history, c.user_texts = [], []
    c._save = lambda: None          # never touch disk from a unit test
    return c


def test_each_finished_task_leaves_one_exchange_behind():
    s = _session()
    s.remember("apply for leave on the 3rd", "Request #568 submitted.", ["apply for leave on the 3rd"])

    assert s.history == [
        {"role": "user", "content": "apply for leave on the 3rd"},
        {"role": "assistant", "content": "Request #568 submitted."},
    ]
    assert s.user_texts == ["apply for leave on the 3rd"]


def test_replies_given_during_a_task_are_kept_as_the_users_words():
    """A reason supplied at the confirmation prompt is as much the user's
    wording as the original request, and the next task must be able to use it."""
    s = _session()
    s.remember("apply for leave", "Done.", ["apply for leave", "doc appointment", "yes"])

    assert s.user_texts == ["apply for leave", "doc appointment", "yes"]


def test_only_the_new_words_are_appended_not_the_ones_passed_in():
    s = _session()
    s.remember("first", "ok", ["first"])
    # second run was handed the existing texts and added its own
    s.remember("second", "ok", ["first", "second", "yes"])

    assert s.user_texts == ["first", "second", "yes"], "prior texts must not double up"


def test_the_history_is_bounded():
    s = _session()
    s.HISTORY_TASKS = 2
    for i in range(5):
        s.remember(f"task {i}", f"answer {i}", [f"task {i}"])

    assert len(s.history) == 4, s.history
    assert s.history[0]["content"] == "task 3", "oldest exchanges are dropped first"
    assert s.history[-1]["content"] == "answer 4"
    # Whole couples only - a user message is never left without its answer.
    assert [m["role"] for m in s.history] == ["user", "assistant", "user", "assistant"]


def test_a_run_that_produced_no_answer_still_leaves_a_well_formed_pair():
    s = _session()
    s.remember("do the thing", None, ["do the thing"])

    assert [m["role"] for m in s.history] == ["user", "assistant"]
    assert s.history[1]["content"] == "(no answer)"


def test_new_conversation_forgets_everything_said():
    s = _session()
    s.remember("apply for leave", "Done.", ["apply for leave", "doc appointment"])
    s.clear()

    assert s.history == []
    assert s.user_texts == []


def test_the_conversation_outlives_the_connection(tmp_path, monkeypatch):
    """The failure the user actually hit. A leave was applied, the server was
    restarted to ship a fix, and the next message ("cancel this leave") arrived
    in a run that had never heard of it - so the agent asked for a request id
    (trace 56fa11a732e5). From the chat window nothing had happened in between,
    which is exactly why it looked like the memory did not work at all."""
    import agent.server as srv

    monkeypatch.setattr(srv, "CONVERSATION_PATH", tmp_path / "conversation.json")

    before = srv.Conversation()
    before.remember("apply for annual leave on 16 september", "Request #5 submitted.",
                    ["apply for annual leave on 16 september"])

    # A whole new process would build a new one from disk.
    after = srv.Conversation()
    assert after.history == before.history, "the conversation did not survive"
    assert after.user_texts == before.user_texts


def test_a_stale_conversation_is_not_resumed(tmp_path, monkeypatch):
    """Yesterday's leave must not silently become the referent of "cancel that
    one"."""
    import json, time

    import agent.server as srv

    path = tmp_path / "conversation.json"
    monkeypatch.setattr(srv, "CONVERSATION_PATH", path)
    monkeypatch.setattr(srv, "CONVERSATION_MAX_AGE", 60)
    path.write_text(json.dumps({
        "saved_at": time.time() - 3600,
        "history": [{"role": "user", "content": "something from an hour ago"}],
        "user_texts": ["something from an hour ago"],
    }))

    assert srv.Conversation().history == []


def test_a_corrupt_conversation_file_does_not_stop_the_server(tmp_path, monkeypatch):
    import agent.server as srv

    path = tmp_path / "conversation.json"
    monkeypatch.setattr(srv, "CONVERSATION_PATH", path)
    path.write_text("{ not json at all")

    assert srv.Conversation().history == []


# ---------------------------------------------------------------------------
# One conversation, several runs
# ---------------------------------------------------------------------------
#
# Every task still gets its own run_id and its own trace - replay, the ledger
# and the cost meter are built on that. But once the model started remembering
# across tasks, listing each run as its own chat misrepresented what happened:
# the user saw several prompts of one conversation appear as unrelated chats.


def test_a_conversation_has_an_identity(tmp_path, monkeypatch):
    import agent.server as srv

    monkeypatch.setattr(srv, "CONVERSATION_PATH", tmp_path / "c.json")
    c = srv.Conversation()
    assert c.id and isinstance(c.id, str)


def test_the_identity_survives_a_restart(tmp_path, monkeypatch):
    """Otherwise a restart would split one conversation into two threads in the
    console, which is the same misreporting in a different place."""
    import agent.server as srv

    monkeypatch.setattr(srv, "CONVERSATION_PATH", tmp_path / "c.json")
    first = srv.Conversation()
    first.remember("show me my leaves", "Here they are.", ["show me my leaves"])

    assert srv.Conversation().id == first.id


def test_starting_a_new_conversation_starts_a_new_thread(tmp_path, monkeypatch):
    import agent.server as srv

    monkeypatch.setattr(srv, "CONVERSATION_PATH", tmp_path / "c.json")
    c = srv.Conversation()
    before = c.id
    c.remember("show me my leaves", "Here they are.", ["show me my leaves"])
    c.clear()

    assert c.id != before, "New task must begin a separate thread, not extend the old one"
    assert c.history == []
