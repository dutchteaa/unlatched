"""Loading recordings and splitting them by phase."""

import contextlib
import json
import os
from threading import Timer

import pytest

from unlatched.record import (
    BEFORE_LOGIN,
    LOGGED_IN,
    Exchange,
    Phase,
    load_lookups,
    load_recording,
    split_by_phase,
    what_is_missing,
)
from unlatched.sandbox import SandboxError


def write(tmp_path, *lines):
    path = tmp_path / "requests.jsonl"
    path.write_text(
        "".join(line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines)
    )
    return path


REQUEST = {
    "id": "a",
    "started": 10.0,
    "method": "GET",
    "path": "/notes?page=2",
    "request_headers": [["Cookie", "s=1"], ["Cookie", "t=2"]],
}


def exchange(started=0.0, method="GET", path="/", status=200, **fields):
    return Exchange(started=started, method=method, path=path, status=status, **fields)


@pytest.mark.parametrize("kind", ["link", "broken link", "pipe", "folder"])
@pytest.mark.parametrize("load", [load_recording, lambda path: load_lookups(path, "0a", set())])
def test_a_container_can_not_choose_what_we_read(tmp_path, load, kind):
    # The proxy and the DNS server can write in their folder. If the app breaks into one, it can put
    # something else there: a link to a file of the user, or a pipe that never ends.
    path, other = tmp_path / "notes.jsonl", tmp_path / "of the user"
    with contextlib.ExitStack() as stack:
        if kind == "link":
            other.write_text(json.dumps({**REQUEST, "name": "a.example.org", "who": "x"}) + "\n")
        if "link" in kind:
            path.symlink_to(other)
        elif kind == "folder":
            path.mkdir()
        else:
            os.mkfifo(path)
            # If we would wait for this pipe, this ends it. So the test can't hang.
            end = Timer(1, os.close, [os.open(path, os.O_RDWR)])
            end.start()
            stack.callback(end.join)
        with pytest.raises(SandboxError, match="not a normal file"):
            load(path)


def test_the_lines_of_one_request_are_joined(tmp_path):
    path = write(
        tmp_path,
        REQUEST,
        {**REQUEST, "id": "b", "path": "/other"},
        {"id": "a", "status": 200, "response_headers": [["Content-Type", "text/html"]]},
        {"id": "a", "canary_received": True},
        {"id": "a", "size": 12},
    )
    first, second = load_recording(path)
    assert first == Exchange(
        started=10.0,
        method="GET",
        path="/notes?page=2",
        request_headers=[("Cookie", "s=1"), ("Cookie", "t=2")],
        status=200,
        response_headers=[("Content-Type", "text/html")],
        size=12,
        canary_received=True,
    )
    assert second.path == "/other"
    assert second.status is None


def test_requests_are_sorted_by_when_they_started(tmp_path):
    path = write(tmp_path, {**REQUEST, "started": 2.0}, {**REQUEST, "id": "b", "started": 1.0})
    assert [e.started for e in load_recording(path)] == [1.0, 2.0]


def test_a_line_that_is_still_being_written_is_ignored(tmp_path):
    assert len(load_recording(write(tmp_path, REQUEST, '{"id": "b", "sta'))) == 1


def test_no_requests_yet(tmp_path):
    assert load_recording(tmp_path / "requests.jsonl") == []


def test_a_request_belongs_to_the_phase_it_started_in():
    before = Phase("before login", None, started=10.0)
    alice = Phase("logged in", "account 1", started=20.0)
    bob = Phase("logged in", "account 2", started=30.0)
    requests = [exchange(t) for t in (10.0, 19.9, 20.0, 35.0)]
    assert split_by_phase(requests, [before, alice, bob]) == {
        before: requests[:2],
        alice: requests[2:3],
        bob: requests[3:],
    }


def test_nothing_is_lost_before_the_first_phase():
    phase = Phase("before login", None, started=10.0)
    assert split_by_phase([exchange(9.0)], [phase]) == {phase: [exchange(9.0)]}


def test_requests_that_are_never_sent_again_have_a_reason():
    assert exchange(method="POST").why_skipped == "can change something"
    assert exchange(method="DELETE").why_skipped == "can change something"
    assert exchange(status=101).why_skipped == "live connection (WebSocket)"
    for folder in ("", "/app"):
        polling = exchange(path=f"{folder}/socket.io/?EIO=4&transport=polling&t=1")
        assert polling.why_skipped == "live connection (WebSocket)"
    assert exchange(status=None).why_skipped == "no answer from the app"
    assert exchange(method="GET").why_skipped is None


@pytest.mark.parametrize("name", ["Cookie", "cookie"])
def test_cookies_are_noticed(name):
    assert exchange(request_headers=[(name, "a=b")]).sent_cookies
    assert not exchange(request_headers=[("Accept", "x")]).sent_cookies


def test_an_empty_step_is_noticed():
    assert "Nothing was recorded" in what_is_missing(BEFORE_LOGIN, [], "unlatched-1")


def test_a_canary_that_was_never_used_is_noticed_while_logged_in():
    assert "unlatched-1" in what_is_missing(LOGGED_IN, [exchange()], "unlatched-1")
    assert what_is_missing(BEFORE_LOGIN, [exchange()], "unlatched-1") is None
    for direction in ("canary_sent", "canary_received"):
        used = [exchange(), exchange(**{direction: True})]
        assert what_is_missing(LOGGED_IN, used, "unlatched-1") is None


def test_only_the_automatic_browser_itself_is_left_out_of_the_lookups(tmp_path):
    # A service can have a name that starts in the same way.
    names = {"browser": "cdn.example.org", "browser.x-1": "a.example.org"}
    path = write(
        tmp_path,
        *(
            {"name": name, "who": f"unlatched-0123456789ab-{who}.unlatched-0123456789ab_app"}
            for who, name in names.items()
        ),
    )
    found = load_lookups(path, "0123456789ab", own_names=set())
    assert found == {"browser.x": ["a.example.org"]}
