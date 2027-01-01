"""Agent mode from start to report: a fake agent, and the real browser, sandbox and checks."""

import json
import re
from types import SimpleNamespace

import pytest
from conftest import FakePerson, docker, docker_objects, eventually
from test_automatic import APPS, LEAKY, TIGHT, compared_with_earlier
from test_mcp import SERVER, close_stdin, kill, started, stop_like_claude_code

from unlatched import sandbox
from unlatched.run import Options, Step, run_app

pytestmark = pytest.mark.docker


class FakeAgent:
    """Does the steps of `play`, and finds everything by the words on the page, like a real one."""

    def __init__(self, play):
        self.playing, self.talk = play(self), []

    def next(self, ours, theirs, seconds):
        assert seconds > 0
        self.ours, self.theirs = ours, theirs
        self.talk.append((ours, theirs))
        return next(self.playing)

    def browse(self, action, words="", text=""):
        ref = ""
        if words:
            found = re.search(rf"{re.escape(words)}.*?\[ref=(\w+)\]", self.theirs)
            assert found, f"no {words} on this page:\n{self.theirs}"
            ref = found[1]
        return Step("browse", {"action": action, "ref": ref, "text": text})

    def account(self):
        """Read the account that we have to use, from what unlatched says."""
        password = re.search(r"Unlatched-\w+-\d", self.ours)[0]
        guest = re.search(r"\bguest\w+", self.ours)
        return SimpleNamespace(name=guest[0] if guest else "unlatched", password=password)


def phase(name, **values):
    return Step("phase", {"phase": name, **values})


def sign_up_for_notes(agent):
    me = agent.account()
    yield agent.browse("click", 'link "Sign up"')
    yield agent.browse("fill", 'textbox "Name"', me.name)
    yield agent.browse("fill", 'textbox "Email"', f"{me.name}@example.com")
    yield agent.browse("fill", 'textbox "Password"', me.password)
    yield agent.browse("fill", 'textbox "Repeat password"', me.password)
    yield agent.browse("click", "checkbox")
    yield agent.browse("click", 'button "Create account"')
    yield agent.browse("goto", text="/")
    if 'textbox "Password"' not in agent.theirs:
        return
    yield agent.browse("fill", 'textbox "Name"', me.name)
    yield agent.browse("fill", 'textbox "Password"', me.password)
    yield agent.browse("click", 'button "Log in"')
    if 'button "Next"' in agent.theirs:
        yield agent.browse("click", 'button "Next"')


def whole_session(agent):
    yield from sign_up_for_notes(agent)
    yield phase("logged_in")
    assert "Log out" in agent.theirs
    yield phase("second_account")
    yield from sign_up_for_notes(agent)
    yield phase("after_logout")
    yield agent.browse("click", 'link "Log out"')
    yield Step("finish", {})


def run_with(play, app, service=None):
    agent, person = FakeAgent(play), FakePerson(interactive=False)
    return run_app(app, person, Options(agent=agent, service=service)), agent, person


def test_an_agent_finds_every_bug_in_leaky(state_dir):
    report, _, _ = run_with(whole_session, LEAKY)
    compared = compared_with_earlier(report)
    assert (compared.new, compared.gone, compared.not_tested) == ([], [], [])
    assert len(compared.same) == len(report.findings) == 10
    assert not report.incomplete
    assert "agent" in report.opened_by
    assert list(state_dir.iterdir()) == []


def test_an_agent_finds_nothing_in_tight():
    report, _, _ = run_with(whole_session, TIGHT)
    assert report.findings == []
    assert not report.incomplete
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.logins == "none of the 4 we tried works"
    assert report.login_by_header == "not accepted"
    # It refuses a second account. We didn't see why, so we don't say that it is closed.
    assert report.sign_up.startswith("not tested")
    assert report.other_accounts.startswith("not tested")


def test_the_second_account_of_an_agent_sees_nothing_if_the_app_is_right():
    report, _, _ = run_with(whole_session, APPS / "tight" / "open-sign-up.yml")
    assert [finding.title for finding in report.findings] == ["Strangers can create an account"]
    assert report.other_accounts.startswith("could not open any of the")
    assert not report.incomplete


def test_sharing_on_purpose_is_no_leak_for_an_agent_either():
    report, _, _ = run_with(whole_session, APPS / "tight" / "shared.yml")
    assert not report.confirmed


def test_an_agent_that_did_not_log_in_can_not_make_a_clean_result():
    def play(agent):
        yield phase("logged_in")
        assert 'textbox "Password"' in agent.theirs  # still at the same place
        yield phase("logged_in", sure=True)
        yield Step("finish", {"sure": True})

    report, _, _ = run_with(play, TIGHT)
    assert report.incomplete


def register(agent):
    me = agent.account()
    yield agent.browse("fill", 'textbox "Username"', me.name)
    yield agent.browse("fill", 'textbox "Password"', me.password)
    yield agent.browse("click", 'button "Register"')


def short_session(agent):
    yield from register(agent)
    yield phase("logged_in")
    yield phase("after_logout")
    yield agent.browse("click", 'button "Log out"')
    yield Step("finish", {})


@pytest.mark.parametrize("name, service", [("homebound", None), ("apart", "web")])
def test_an_agent_gives_the_same_result_as_the_automatic_browser(name, service):
    # One app that only works on its own address, and one with its API on another port.
    app = APPS / name / "docker-compose.yml"
    report, _, _ = run_with(short_session, app, service)
    automatic = run_app(app, FakePerson(interactive=False), Options(service=service))
    titles = {finding.title for finding in automatic.findings}
    # Here the agent left out the second account.
    titles -= {"Strangers can create an account", "Other accounts can open your private pages"}
    assert titles
    assert {finding.title for finding in report.findings} == titles
    assert report.other_accounts.startswith("not tested")


def call(client, tool, **values):
    number = next(client.numbers)
    # With a token, the server says that it is still busy. Without that, the client stops waiting.
    about = {"name": f"unlatched_{tool}", "arguments": values, "_meta": {"progressToken": number}}
    client.send("tools/call", number, **about)
    return client.result_of(number)


def test_a_whole_session_over_mcp_saves_the_same_report(state_dir, tmp_path):
    agent = FakeAgent(whole_session)
    with started(*SERVER, "--yes") as (_, client):
        said, failed = call(client, "start", compose_file=str(LEAKY), output=str(tmp_path))
        while "Saved as" not in said:
            assert not failed, said
            step = agent.next(said, said, 1)
            said, failed = call(client, step.tool, **step.values)
    assert said.startswith("Something was found.") and not failed
    saved = json.loads((tmp_path / "unlatched-report.json").read_text())
    assert len(saved["findings"]) == 10
    assert list(state_dir.iterdir()) == []


@pytest.mark.parametrize("stop", [kill, close_stdin, stop_like_claude_code])
def test_a_session_that_is_stopped_halfway_leaves_nothing_behind(state_dir, stop):
    with started(*SERVER, "--yes") as (process, client):
        said, failed = call(client, "start", compose_file=str(TIGHT))
        assert not failed, said
        [run] = sandbox.leftover_runs()
        try:
            assert docker("ps", "-q", "--filter", f"name=unlatched-{run}-browser")
            stop(process)
            process.wait(40)
            eventually(lambda: not docker_objects(run) and not sandbox.leftover_runs())
            assert list(state_dir.iterdir()) == []
        finally:
            process.kill()
            sandbox.cleanup(run)
