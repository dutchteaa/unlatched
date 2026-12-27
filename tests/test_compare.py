"""Comparing with an earlier report: what is new, gone, or just not tested this time."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_report import (
    FINE,
    FROM_HERE,
    LEAK,
    REMOTE_USER,
    others,
    report,
    result,
    well_known,
)

from unlatched.automatic import COMMON_LOGINS, StrangerCheck
from unlatched.browser import REFUSED
from unlatched.classify import Verdict
from unlatched.compare import OLD_PACKED, Check, ReportError, compare, load_report, place
from unlatched.replay import (
    APP_REFUSES,
    APP_SILENT,
    LOGIN_ENDED,
    PROXY_STOPPED,
    UNREADABLE,
    ListingCheck,
    LoginHeaderCheck,
    LogoutCheck,
)
from unlatched.report import to_json, to_markdown, to_text
from unlatched.run import not_tested
from unlatched.sandbox import new_canary

CONFIRMED, REVIEW, PROTECTED = Verdict.CONFIRMED, Verdict.REVIEW, Verdict.PROTECTED


@pytest.fixture
def saved(tmp_path):
    """Save a report and read it again, like the user does."""

    def save(built):
        path = tmp_path / "unlatched-report.json"
        path.write_text(to_json(built))
        return load_report(path)

    return save


def difference(old, new):
    c = compare(old, new.findings, new.pages, new.closed, new.images)
    return tuple(
        sorted(path for finding in group for path in finding.paths)
        for group in (c.new, c.same, c.gone, c.not_tested)
    )


# --- The same address in two runs --------------------------------------------


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("/files/540360d933b9.txt", "/files/14ed8b4ac271.txt"),
        ("/files/unlatched-872b3628.txt", "/files/unlatched-0f8702a8.txt"),
        ("/notes/7", "/notes/12"),
        ("/a/0b9f3c52-7c1e-4a53-9d5e-3f1f6f0f9a11", "/a/AB9F3C52-7C1E-4A53-9D5E-3F1F6F0F9A11"),
        ("/s/aB3dE5fG7hJ9kL1mN3pQ", "/s/Zx9wV7uT5sR3qP1oN8mL"),
        ("/s/V1StGXR8_Z5jdHi6B-myT", "/s/k3Jd92Xa-Lq0PzR7t_wEr"),
        ("/s/clh3x2k9d0000qzrmn83h", "/s/clh7a9f2b0001vbtyq5x1"),
        # Short codes, also without a digit or with a hyphen in them.
        ("/s/ypGnQZqPtC", "/s/LrFxSkbfMv"),
        ("/s/bQRT-4Z0kN", "/s/x4Bt8Tu9yo"),
        ("/api/list?page=1&q=one", "/api/list?q=two&page=2"),
        ("http://localhost:8000/notes/7", "http://localhost:8000/notes/12"),
    ],
)
def test_names_that_the_app_makes_up_do_not_matter(one, other):
    assert place(one) == place(other)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("/files/540360d933b9.txt", "/files/540360d933b9.png"),
        ("/api/getUserByName", "/api/getFilesByTag"),
        ("/api/getUserById", "/api/getFileById"),
        ("/api/notifications", "/api/subscriptions"),
        ("/s/release-notes-2", "/s/known-problems-2"),
        ("/api/oauth2callback", "/api/oauth2register"),
        # Short names with capitals, and words with only the letters of a hexadecimal number.
        ("/api/getMyApi", "/api/setMyUrl"),
        ("/api/getMyApi", "/api/7"),
        ("/api/myApiKey", "/api/getMyIds"),
        ("/decaf-bed", "/bad-facade"),
        ("/decaf-bed", "/123"),
        ("/api/list", "/api/list?all=1"),
        ("/api/list", "http://localhost:8000/api/list"),
        ("http://localhost:8000/", "http://localhost:9000/"),
        ("/", "/api"),
    ],
)
def test_other_addresses_are_not_the_same(one, other):
    assert place(one) != place(other)


WITH_OUR_TEXT = ["/files/{}.txt", "/notes/{}", "/a/my_{}-cover.png", "/open?{}", "/open?name={}"]


@pytest.mark.parametrize("address", WITH_OUR_TEXT)
def test_our_own_text_is_the_same_in_every_run(address):
    """About 1 in 13 has too few letters between its digits to look like a code."""
    texts = ["unlatched-63639244", "unlatched-fc310842", "unlatched-abcdefab"]
    texts += [new_canary() for _ in range(2000)]
    # Some apps write a name in another way in the address.
    texts += ["UNLATCHED-63639244", "unlatched_63639244", "unlatched63639244"]
    assert {place(address.format(text)) for text in texts} == {
        place(address.format("unlatched-872b3628"))
    }


@pytest.mark.parametrize(
    ("one", "other"),
    [
        # Not our text: too short, or a normal word.
        ("/files/unlatched-63639244.txt", "/files/unlatched-6363924.txt"),
        ("/files/unlatched-63639244.txt", "/files/unlatched-feedback.txt"),
        ("/unlatched-settings", "/unlatched-feedback"),
        ("/unlatchedsettings", "/unlatchedfeedback"),
        ("/files/unlatched-63639244.txt", "/files/63639244.txt?all"),
        # Our text in another place.
        ("/files/unlatched-63639244.txt", "/files/unlatched-63639244.png"),
        ("/files/unlatched-63639244", "/notes/unlatched-63639244"),
        ("/open?unlatched-63639244", "/open?all"),
        ("/open?name=unlatched-63639244", "/open?file=unlatched-63639244"),
    ],
)
def test_our_own_text_hides_no_other_difference(one, other):
    assert place(one) != place(other)


# --- What changed ------------------------------------------------------------


def upload(name, verdict=CONFIRMED, canary="unlatched-1"):
    reason = f"the answer contains {canary}" if verdict == CONFIRMED else ""
    return result(f"/files/{name}", verdict, reason)


def test_two_runs_on_the_same_app_show_no_difference(saved):
    old = report([LEAK, upload("540360d933b9.txt"), FINE])
    new = report([upload("14ed8b4ac271.txt", canary="unlatched-2"), LEAK, FINE])
    assert difference(saved(old), new) == (
        [],
        sorted(["/files/14ed8b4ac271.txt", LEAK.path]),
        [],
        [],
    )


@pytest.mark.parametrize("one", ["unlatched-63639244", "unlatched-fc310842", "unlatched-abcdefab"])
@pytest.mark.parametrize("other", ["unlatched-872b3628", "unlatched-50938420"])
def test_our_own_text_makes_no_difference(saved, one, other):
    def run(text, verdict):
        # An address that is open, and one that is only open in one of the runs.
        pages = [upload(f"{text}.txt", canary=text), upload(f"{text}.png", verdict, text)]
        pages += [result(a.format(text), REVIEW) for a in WITH_OUR_TEXT[1:]]
        return report([*pages, result(f"/users/{text}", PROTECTED)])

    everything = sorted(path for f in run(other, CONFIRMED).findings for path in f.paths)
    old, new = saved(run(one, CONFIRMED)), run(other, CONFIRMED)
    assert difference(old, new) == ([], everything, [], [])

    # A closed address in the new report, and one in the old report.
    assert difference(old, run(other, PROTECTED))[2] == [f"/files/{one}.png"]
    old = saved(run(one, PROTECTED))
    assert difference(old, new)[0] == [f"/files/{other}.png"]
    assert compare(old, new.findings, new.pages, new.closed, new.images).unknown == set()


def test_a_page_with_a_name_like_our_text_is_still_new(saved):
    known = upload("unlatched-63639244.txt")
    new = report([upload("unlatched-872b3628.txt"), upload("unlatched-feedback.txt")])
    assert difference(saved(report([known])), new) == (
        ["/files/unlatched-feedback.txt"],
        ["/files/unlatched-872b3628.txt"],
        [],
        [],
    )


def test_a_new_leak_is_new_also_next_to_an_old_one(saved):
    new = report([LEAK, result("/api/users", CONFIRMED, LEAK.reason)])
    # Both are in one finding, because they are the same problem.
    assert len(new.findings) == 1
    assert difference(saved(report([LEAK])), new) == (["/api/users"], [LEAK.path], [], [])


def test_an_address_that_is_closed_now_is_gone(saved):
    new = report([result(LEAK.path, PROTECTED)])
    assert difference(saved(report([LEAK])), new) == ([], [], [LEAK.path], [])


@pytest.mark.parametrize("verdict", [Verdict.SKIPPED, Verdict.PUBLIC, Verdict.SHIPPED])
def test_only_a_closed_address_is_gone(saved, verdict):
    # A page that is public before login is still open, so the problem may not be solved.
    new = report([result(LEAK.path, verdict)])
    assert difference(saved(report([LEAK])), new) == ([], [], [], [LEAK.path])


def test_a_page_that_the_browser_did_not_open_is_never_gone(saved):
    assert difference(saved(report([LEAK, FINE])), report([FINE])) == ([], [], [], [LEAK.path])


def test_a_problem_that_got_worse_is_new(saved):
    old = report([result("/a", REVIEW, "looks odd")])
    new = report([result("/a", CONFIRMED, "has our text")])
    assert difference(saved(old), new) == (["/a"], [], [], [])
    # The other way around, we already knew that this address is open.
    assert difference(saved(new), old) == ([], ["/a"], [], [])


def test_the_same_address_in_another_check_is_another_problem(saved):
    old = report([result("/notes/7", PROTECTED)])
    new = report([result("/notes/7", PROTECTED)], others=others(result("/notes/7", CONFIRMED)))
    assert difference(saved(old), new)[0] == ["/notes/7"]


def test_findings_about_the_whole_app_do_not_depend_on_the_address(saved):
    def built(page):
        return report(
            [FINE],
            logout=LogoutCheck(tested=2, still_open=[page]),
            stranger=StrangerCheck(login="admin / admin", login_page=page, sign_up="yes"),
            others=others(result(page, REVIEW, "came across it")),
        )

    new, same, gone, not_tested = difference(saved(built("/a")), built("/b"))
    assert (new, gone, not_tested) == ([], [], [])
    assert len(same) == 4


CLOSED = StrangerCheck(
    tried=len(COMMON_LOGINS),
    sign_up_page="/signup",
    no_sign_up="could not create a second account",
)


def everything(**options):
    listing = result("/files/", CONFIRMED, "the list of files contains x")
    return report(
        [LEAK],
        listings=ListingCheck([listing]),
        logout=LogoutCheck(tested=2, still_open=["/a"]),
        stranger=StrangerCheck(login="admin / admin", login_page="/", sign_up="yes"),
        others=others(result("/notes/7", CONFIRMED, "can read it")),
        well_known=well_known(("/metrics", REVIEW, "numbers")),
        **options,
    )


def test_every_check_can_say_that_a_problem_is_gone(saved):
    fixed = report(
        [result(LEAK.path, PROTECTED)],
        listings=ListingCheck(closed=["/files/"]),
        logout=LogoutCheck(tested=2),
        stranger=CLOSED,
        others=others(closed=["/notes/9"]),
        well_known=well_known(closed=["/metrics"]),
    )
    new, same, gone, not_tested = difference(saved(everything()), fixed)
    assert (new, same, not_tested) == ([], [], [])
    assert len(gone) == 7


def test_a_port_that_the_earlier_run_never_asked_is_not_blamed_on_an_update(saved):
    metrics = "http://localhost:9090/metrics"
    now = report([FINE], well_known=well_known((metrics, REVIEW, "numbers")))
    # The same address on the part that we open was tested, but that is another server.
    old = saved(report([FINE], well_known=well_known(closed=["/metrics"])))
    comparison = compare(old, now.findings, now.pages, now.closed, now.images)
    assert comparison.unknown == {metrics}
    asked = saved(report([FINE], well_known=well_known(closed=[metrics])))
    comparison = compare(asked, now.findings, now.pages, now.closed, now.images)
    assert [f.paths for f in comparison.new] == [[metrics]]
    assert comparison.unknown == set()
    # A port that doesn't answer this time says nothing about what we found there before.
    assert difference(saved(now), report([FINE])) == ([], [], [], [metrics])


def test_a_check_that_did_not_run_says_nothing_about_an_old_problem(saved):
    nothing = report(
        [FINE],
        logout=LogoutCheck(not_tested="no logout request was recorded"),
        stranger=StrangerCheck(tried=1, no_sign_up="found no sign-up page"),
    )
    new, same, gone, not_tested = difference(saved(everything()), nothing)
    assert (new, same, gone) == ([], [], [])
    assert len(not_tested) == 7


def test_a_login_that_we_could_not_judge_is_not_gone(saved):
    found = StrangerCheck(login="admin / admin", tried=1, sign_up="a second visitor could")
    old = saved(report([FINE], stranger=found))
    # Three were refused, and of the first one we don't know.
    unclear = StrangerCheck(
        tried=3,
        no_login="not tested: the app did not show if admin / admin works",
        no_sign_up="not tested: the app did not show if it made a second account",
    )
    new, same, gone, not_tested = difference(old, report([FINE], stranger=unclear))
    assert (new, same, gone) == ([], [], [])
    assert len(not_tested) == 2
    refused = StrangerCheck(tried=4, no_sign_up="could not create a second account")
    assert len(difference(old, report([FINE], stranger=refused))[2]) == 2


def with_headers(**values):
    return report([FINE], login_headers=LoginHeaderCheck(**{"tried": 1, **values}))


def test_a_login_by_header_is_only_gone_if_nothing_worked_this_time(saved):
    old = saved(with_headers(user=REMOTE_USER))
    # It is about the whole app, so the pages can be others.
    again = with_headers(user=replace(REMOTE_USER, paths=["/files/1"]))
    assert difference(old, again) == ([], ["/files/1"], [], [])
    assert difference(old, with_headers()) == ([], [], REMOTE_USER.paths, [])
    not_tested = ([], [], [], REMOTE_USER.paths)
    assert difference(old, with_headers(tried=0, not_tested="no private page")) == not_tested
    # The name of our account can be the only one that works.
    assert difference(old, with_headers(only_admin=True)) == not_tested


def test_the_two_kinds_of_headers_are_two_problems(saved):
    new = with_headers(place=FROM_HERE)
    assert difference(saved(with_headers(user=REMOTE_USER)), new) == (
        FROM_HERE.paths,
        [],
        REMOTE_USER.paths,
        [],
    )
    # This one doesn't need a name.
    assert difference(saved(new), with_headers(only_admin=True))[2] == FROM_HERE.paths


def without_the_check(built):
    """Return the JSON from before this check was there."""
    data = json.loads(to_json(built))
    del data["login_by_header"]
    return json.dumps(data)


def test_a_check_that_the_earlier_run_did_not_have_is_not_blamed_on_an_update(saved, tmp_path):
    logout = LogoutCheck(tested=1, still_open=["/notes/1"])
    headers = LoginHeaderCheck(user=REMOTE_USER, tried=1)
    path = tmp_path / "old.json"
    path.write_text(without_the_check(report([FINE])))
    blamed = "The earlier run did not do this test"

    text = to_text(compared(load_report(path), report([FINE], login_headers=headers)))
    assert "NEW, CONFIRMED: Anyone can say that they are you" in text
    assert blamed in text
    assert blamed in to_markdown(compared(load_report(path), report([FINE], login_headers=headers)))
    # The other checks were there, also for the same address.
    text = to_text(compared(load_report(path), report([FINE], logout=logout)))
    assert "NEW, CONFIRMED: You stay logged in" in text
    assert blamed not in text
    assert blamed not in to_markdown(compared(load_report(path), report([FINE], logout=logout)))
    # An old finding that stayed the same gets no warning in Markdown, even after a crash.
    crashed_same = saved(report([FINE], logout=logout, crashed=["db"]))
    assert blamed not in to_markdown(compared(crashed_same, report([FINE], logout=logout)))
    both = to_text(
        compared(load_report(path), report([FINE], logout=logout, login_headers=headers))
    )
    assert both.count(blamed) == 1
    assert "did not test every address" not in both

    assert blamed not in to_text(compared(saved(report([FINE])), with_headers(user=REMOTE_USER)))
    for old in (with_headers(tried=0, not_tested="x"), with_headers(only_admin=True)):
        assert blamed in to_text(compared(saved(old), with_headers(user=REMOTE_USER)))
    # Local headers do not need the name of our account, so --manual did test them.
    assert blamed not in to_text(
        compared(saved(with_headers(only_admin=True)), with_headers(place=FROM_HERE))
    )
    # In --manual, a local header working still means user headers only tried admin.
    manual_local = saved(
        report(
            [FINE],
            opened_by="you, in your own browser",
            login_headers=LoginHeaderCheck(tried=1, only_admin=True, place=FROM_HERE),
        )
    )
    assert blamed in to_text(compared(manual_local, with_headers(user=REMOTE_USER)))
    auto_local = saved(with_headers(place=FROM_HERE))
    assert blamed not in to_text(compared(auto_local, with_headers(user=REMOTE_USER)))


def test_checks_that_the_earlier_run_did_not_finish_are_not_blamed_on_an_update(saved):
    blamed = "The earlier run did not do this test"
    # New findings for each whole-app check: logout, login, sign-up, sharing, user/local headers.
    logout = report([FINE], logout=LogoutCheck(tested=1, still_open=["/me"]))
    login = report([FINE], stranger=StrangerCheck(login="admin / admin", login_page="/login"))
    sign_up = report([FINE], stranger=StrangerCheck(sign_up="a second visitor could create one"))
    sharing = report([FINE], others=others(result("/notes/1", REVIEW, "came across it")))
    user_header = with_headers(user=REMOTE_USER)
    local_header = with_headers(place=FROM_HERE)
    all_cases = [logout, login, sign_up, sharing, user_header, local_header]

    # A script that didn't load does not mean the checks that ran were skipped.
    missed_script = saved(
        report(
            [FINE],
            stranger=CLOSED,
            others=others(),
            not_loaded=["https://127.0.0.1:4000/app.js"],
        )
    )
    for new in all_cases:
        assert blamed not in to_text(compared(missed_script, new))

    # A run that stopped halfway marks only the checks whose own line says they were not tested.
    stopped_late = saved(
        report(
            [FINE],
            stranger=replace(not_tested(PROXY_STOPPED), sign_up="", no_sign_up=REFUSED),
            others=others(),
            login_headers=LoginHeaderCheck(not_tested=PROXY_STOPPED),
            not_complete=[PROXY_STOPPED],
        )
    )
    for new in (login, user_header, local_header):
        assert blamed in to_text(compared(stopped_late, new))
    for new in (logout, sign_up, sharing):
        assert blamed not in to_text(compared(stopped_late, new))

    # When a part crashed, private-page checks can look clean for the wrong reason.
    crashed = saved(report([FINE], stranger=CLOSED, others=others(), crashed=["db"]))
    for new in (logout, sharing, user_header, local_header):
        assert blamed in to_text(compared(crashed, new))
    for new in (login, sign_up):
        assert blamed not in to_text(compared(crashed, new))

    # Unreadable pages (both 0.4.0 UNREADABLE and 0.3.0 OLD_PACKED) hide our test text from
    # sharing and header checks, not from logout/login/sign-up.
    for reason in (UNREADABLE, OLD_PACKED):
        packed = saved(report([FINE], stranger=CLOSED, others=others(), not_complete=[reason]))
        for new in (sharing, user_header, local_header):
            assert blamed in to_text(compared(packed, new))
        for new in (logout, login, sign_up):
            assert blamed not in to_text(compared(packed, new))

    # A complete earlier run that skipped individual checks warns for those checks only.
    partial = saved(
        report(
            [FINE],
            logout=LogoutCheck(not_tested="found no logout button"),
            stranger=replace(not_tested("only the automatic browser"), no_login="", tried=2),
        )
    )
    for new in (logout, login, sign_up, sharing):
        assert blamed in to_text(compared(partial, new))
    for new in (user_header, local_header):
        assert blamed not in to_text(compared(partial, new))

    # Edge cases: session ended before logout, every login worked, no login page.
    ended = saved(report([FINE], session_ended=True, logout=LogoutCheck(not_tested=LOGIN_ENDED)))
    assert blamed in to_text(compared(ended, logout))
    ended_closed = saved(report([FINE], session_ended=True))
    assert blamed in to_text(compared(ended_closed, logout))
    # If the app stopped answering or started refusing everything, any check can look closed.
    for reason in (APP_SILENT, APP_REFUSES):
        broken = saved(report([FINE], stranger=CLOSED, others=others(), not_complete=[reason]))
        for new in all_cases:
            assert blamed in to_text(compared(broken, new))
    # In the other direction, a 403 ban makes every refusal suspect, so nothing is marked closed.
    banned_now = report([FINE], stranger=CLOSED, others=others(), not_complete=[APP_REFUSES])
    assert banned_now.closed == set()
    # Unreadable pages or a crash in this run never mark private-page findings gone either.
    unreadable_now = report([FINE], stranger=CLOSED, others=others(), not_complete=[UNREADABLE])
    assert {Check.SHARING, Check.LOGIN_HEADER, Check.LOCAL_HEADER}.isdisjoint(unreadable_now.closed)
    assert Check.LOGOUT in unreadable_now.closed
    crashed_now = report([FINE], stranger=CLOSED, others=others(), crashed=["db"])
    assert {Check.LOGOUT, Check.SHARING, Check.LOGIN_HEADER, Check.LOCAL_HEADER}.isdisjoint(
        crashed_now.closed
    )
    every = saved(
        report(
            [FINE],
            stranger=StrangerCheck(
                tried=len(COMMON_LOGINS), no_login="every name and password works"
            ),
        )
    )
    assert blamed in to_text(compared(every, login))
    # The app looked at only some of the logins, so the one that works now can be older.
    for tried in range(1, len(COMMON_LOGINS)):
        some = saved(report([FINE], stranger=StrangerCheck(tried=tried)))
        assert blamed in to_text(compared(some, login))
    no_login = saved(
        report([FINE], stranger=StrangerCheck(no_login="not tested: found no login page"))
    )
    assert blamed in to_text(compared(no_login, login))

    # On a normal complete earlier run where all checks ran, none of the new findings warn.
    complete = saved(report([FINE], stranger=CLOSED, others=others()))
    for new in all_cases:
        assert blamed not in to_text(compared(complete, new))
    # Not finding a sign-up page still means the earlier run looked for one.
    no_signup_page = saved(
        report(
            [FINE],
            stranger=StrangerCheck(tried=len(COMMON_LOGINS), no_sign_up="found no sign-up page"),
        )
    )
    assert blamed not in to_text(compared(no_signup_page, sign_up))


def test_a_030_report_with_the_old_packed_twice_text_still_warns(tmp_path):
    blamed = "The earlier run did not do this test"
    data = json.loads((Path(__file__).parent / "data" / "leaky-report.json").read_text())
    data["findings"] = []
    data["other_accounts"] = "could not open any of the 3 private pages with our test text"
    data["login_by_header"] = "not accepted"
    data["not_complete"] = [OLD_PACKED]
    old_file = tmp_path / "old-030.json"
    old_file.write_text(json.dumps(data))
    old = load_report(old_file)

    sharing = report([FINE], others=others(result("/notes/1", REVIEW, "came across it")))
    for new in (sharing, with_headers(user=REMOTE_USER), with_headers(place=FROM_HERE)):
        assert blamed in to_text(compared(old, new))
    logout = report([FINE], logout=LogoutCheck(tested=1, still_open=["/me"]))
    assert blamed not in to_text(compared(old, logout))


def test_everything_is_new_after_a_clean_report(saved):
    new, *others_ = difference(saved(report([result(LEAK.path, PROTECTED)])), everything())
    assert len(new) == 7
    assert others_ == [[], [], []]


# --- In the report ----------------------------------------------------------


def compared(old, new):
    new.comparison = compare(old, new.findings, new.pages, new.closed, new.images)
    return new


def test_new_findings_come_first_and_the_rest_is_short(saved):
    old = report([LEAK, result("/old", CONFIRMED, "x"), result("/lost", CONFIRMED, "x")])
    new = report(
        [LEAK, result("/fresh", CONFIRMED, LEAK.reason), result("/old", PROTECTED), FINE],
    )
    text = to_text(compared(saved(old), new))
    assert "1 new, 1 the same, 1 gone, 1 not tested this time" in text
    assert "NEW, CONFIRMED: Anyone can read this without logging in" in text
    # The command is for the new address, and not for the first one of the whole finding.
    assert "/fresh\n" in text.partition("Try it: curl")[2]
    assert text.count("Try it:") == 1
    assert text.index("/fresh") < text.index(LEAK.path) < text.index("/old") < text.index("/lost")
    assert "can still be there" in " ".join(text.split())
    # The saved report has everything.
    assert to_markdown(new).count("```bash") == 1
    assert LEAK.path in to_markdown(new)


def test_only_something_new_counts_as_found(saved):
    assert not compared(saved(report([LEAK])), report([LEAK])).found
    assert compared(saved(report([FINE])), report([LEAK])).found
    assert report([LEAK]).found


def test_nothing_new_is_not_the_same_as_nothing_found(saved):
    text = to_text(compared(saved(report([LEAK])), report([LEAK])))
    assert "Nothing new" in text
    assert "Nothing found" not in text
    assert "1 confirmed" in text
    # There is no command on the screen to try.
    assert "--keep" not in text
    assert "--keep" in to_text(report([LEAK]))


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_a_new_finding_on_an_address_that_was_not_tested_before_says_so(saved, write):
    fresh = result("/fresh", CONFIRMED, "x")
    was_closed = compared(saved(report([result("/fresh", PROTECTED)])), report([fresh]))
    assert "earlier run did not test" not in " ".join(write(was_closed).split())
    unknown = compared(saved(report([FINE])), report([fresh]))
    assert "earlier run did not test" in " ".join(write(unknown).split())


IMAGES = [{"service": "web", "image": "app:latest", "digest": "sha256:1"}]
NEWER = [{"service": "web", "image": "app:latest", "digest": "sha256:2"}]
WORKER = {"service": "worker", "image": "worker:1", "digest": "sha256:3"}


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_the_report_says_if_the_app_itself_changed(saved, write):
    old = saved(report([FINE], images=IMAGES))
    assert "same version of the app" in write(compared(old, report([FINE], images=IMAGES)))
    text = write(compared(old, report([FINE], images=NEWER)))
    assert "Updated since then: web" in text
    added = write(compared(old, report([FINE], images=[*IMAGES, WORKER])))
    assert "Added since then: worker" in added
    assert "Updated since then" not in added
    removed = write(
        compared(saved(report([FINE], images=[*IMAGES, WORKER])), report([FINE], images=IMAGES))
    )
    assert "Removed since then: worker" in removed
    assert "Updated since then" not in removed
    both = " ".join(write(compared(old, report([FINE], images=[*NEWER, WORKER]))).split())
    assert "Updated since then: web. Added since then: worker" in both


# --- Reading an earlier report ----------------------------------------------


def test_the_saved_report_has_every_tested_address(saved):
    built = report([LEAK, FINE, result("/gone", Verdict.SKIPPED, "x")], images=IMAGES)
    data = json.loads(to_json(built))
    assert {(p["path"], p["result"]) for p in data["pages"]} == {
        (LEAK.path, "confirmed"),
        ("/me", "protected"),
    }
    assert data["images"] == IMAGES


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("# unlatched report", "not a JSON report"),
        ("[]", "not a JSON report"),
        ('{"some": "file"}', "not a JSON report"),
        ('{"format": 1, "findings": []}', "older version"),
        ('{"format": 99, "findings": []}', "newer version"),
        ('{"format": 2, "findings": [{}]}', "not a JSON report"),
        ('{"format": 2, "findings": 5, "created": "x", "pages": [], "images": []}', "not a JSON"),
        ("\x00\x01", "not a JSON report"),
    ],
)
def test_a_file_that_can_not_be_compared_is_refused(tmp_path, content, message):
    path = tmp_path / "old.json"
    path.write_text(content)
    with pytest.raises(ReportError, match=message):
        load_report(path)


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(ReportError, match="Can't read"):
        load_report(tmp_path / "gone.json")
