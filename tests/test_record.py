"""Loading recordings and splitting them by phase."""

import json

import pytest

from unlatched.record import (
    BEFORE_LOGIN,
    LOGGED_IN,
    Exchange,
    Phase,
    load_recording,
    split_by_phase,
    summarize,
    what_is_missing,
)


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


def test_the_summary_counts_each_url_once_and_every_skipped_request():
    summary = summarize(
        [
            exchange(path="/a"),
            exchange(path="/a"),
            exchange(path="/a?x=1"),
            exchange(path="/a", method="HEAD"),
            exchange(path="/login", method="POST"),
            exchange(path="/a", method="DELETE"),
            exchange(path="/ws", status=101),
            exchange(path="/gone", status=None),
        ]
    )
    assert summary.total == 8
    assert summary.replayable == 3
    assert summary.skipped == {
        "can change something (DELETE, POST)": 2,
        "live connection (WebSocket)": 1,
        "no answer from the app": 1,
    }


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
