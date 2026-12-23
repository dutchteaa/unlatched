"""The report must be clear, honest about what was skipped, and free of credentials."""

import json
from collections import Counter

import pytest

from unlatched.classify import Result, Verdict
from unlatched.compose import Change
from unlatched.replay import LoggedOutCheck, LogoutCheck
from unlatched.report import build_report, save_report, to_json, to_markdown, to_text

URL = "http://127.0.0.1:4000"


def result(path, verdict, reason=""):
    return Result(path, verdict, reason, "account 1")


def report(results=(), listings=(), logout=None, **options):
    check = LoggedOutCheck(results=list(results), skipped=options.pop("skipped", Counter()))
    check.session_ended = options.pop("session_ended", False)
    return build_report(
        app="docker-compose.yml",
        url=URL,
        logged_out=check,
        listings=list(listings),
        logout=logout or LogoutCheck(tested=1),
        **{
            "changes": [],
            "opened_by": "the automatic browser",
            "canary_seen": True,
            **options,
        },
    )


LEAK = result("/api/notes?page=1&x='", Verdict.CONFIRMED, "the answer contains unlatched-1")
CHECK = result("/settings", Verdict.REVIEW, "gives the same answer as with your login")
FINE = result("/me", Verdict.PROTECTED)


def test_confirmed_findings_come_first():
    text = to_text(report([CHECK, LEAK, FINE]))
    assert text.index("/api/notes") < text.index("/settings")
    assert "CONFIRMED" in text
    assert "/me" not in text


def test_pages_with_the_same_problem_are_one_finding():
    many = [
        result(f"/p{i}", Verdict.REVIEW, "gives the same answer as with your login")
        for i in range(30)
    ]
    built = report(many)
    assert len(built.findings) == 1
    text = to_text(built)
    assert "/p0" in text
    assert "20 more" in text
    # The saved report has all of them.
    assert "/p29" in to_markdown(built)


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_a_finding_can_be_reproduced(write):
    text = write(report([LEAK]))
    assert "curl 'http://127.0.0.1:4000/api/notes?page=1&x='\"'\"''" in text
    assert "--keep" in text


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_nothing_found_never_sounds_like_a_guarantee(write):
    text = write(report([FINE, result("/", Verdict.PUBLIC)]))
    assert "Nothing found in the 2 requests we tested" in text
    assert "safe" not in text.lower()
    assert "secure" not in text.lower()


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_testing_nothing_is_not_a_result(write):
    built = report([result("/gone", Verdict.SKIPPED, "did not work with your login either")])
    text = write(built)
    assert "Nothing was tested" in text
    assert "Nothing found" not in text
    assert built.tested == 0


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_what_was_skipped_is_always_shown(write):
    text = write(
        report(
            [result("/gone", Verdict.SKIPPED, "did not work with your login either"), FINE]
            + [result(f"/{i}.css", Verdict.SHIPPED) for i in range(3)],
            skipped=Counter({"can change something": 4}),
            logout=LogoutCheck(not_tested="no logout request was recorded"),
            session_ended=True,
        )
    )
    assert "4 can change something" in text
    assert "1 did not work with your login either" in text
    assert "3 came with the app" in text
    assert "not tested: no logout request was recorded" in text
    assert "session ended" in text


def test_sessions_after_logout_are_one_finding_without_credentials():
    logout = LogoutCheck(tested=2, still_open=["/a", "/b"], token_expires=1800000000)
    built = report(logout=logout)
    [finding] = built.findings
    assert finding.verdict == Verdict.CONFIRMED
    text = to_text(built)
    assert "<your-session-cookie>" in text
    assert "2027-01-15" in text


def test_confirmed_findings_are_reported_privately():
    assert "privately" in to_text(report([LEAK]))
    assert "privately" not in to_text(report([CHECK]))


def test_listings_are_findings_too():
    listing = result("/files/", Verdict.CONFIRMED, "the list of files contains unlatched-1.txt")
    built = report([FINE], [listing])
    assert built.found
    assert built.tested == 2
    assert "list" in built.findings[0].title.lower()


def test_what_the_app_asks_for_is_in_the_report():
    changes = [Change("web", "privileged", "removed", host_power=True), Change("web", "x", "y")]
    text = to_markdown(report([FINE], changes=changes))
    assert "privileged" in text
    assert "web" in text


def test_a_canary_that_was_never_saved_is_mentioned():
    assert "test text could not be saved" in to_text(report([FINE], canary_seen=False))
    assert "test text" not in to_text(report([FINE]))


def test_the_report_is_saved_for_the_user_only(tmp_path):
    paths = save_report(report([LEAK]), tmp_path / "new")
    assert [p.name for p in paths] == ["unlatched-report.md", "unlatched-report.json"]
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in paths)
    assert json.loads(paths[1].read_text())["tested"] == 1


def test_json_has_everything():
    data = json.loads(to_json(report([LEAK, CHECK, FINE])))
    assert [f["verdict"] for f in data["findings"]] == ["confirmed", "review"]
    assert data["findings"][0]["paths"] == [LEAK.path]
    assert data["tested"] == 3
    assert data["verdicts"]["protected"] == 1


def test_markdown_can_not_be_broken_by_an_address():
    text = to_markdown(report([result("/a`<script>|b", Verdict.CONFIRMED, "x")]))
    assert "<script>" not in text.replace("`` /a`<script>|b ``", "").split("```")[0]
