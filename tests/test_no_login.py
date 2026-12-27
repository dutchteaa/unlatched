"""An app without a login: say what we saw, and never that there is no login."""

import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import FakePerson
from test_automatic import OPEN_LIST
from test_compare import difference, saved  # noqa: F401
from test_limits import whole_run  # noqa: F401
from test_replay import ALICE, BEFORE, CANARY, get, web  # noqa: F401
from test_report import FINE, FROM_HERE, LEAK, URL, others, report

from unlatched import run
from unlatched.classify import Verdict
from unlatched.compare import Check, load_report
from unlatched.replay import LoginHeaderCheck
from unlatched.report import OpenApp, to_json, to_markdown, to_text
from unlatched.run import Options, run_app
from unlatched.sandbox import SandboxError

USED = {"pages": 3, "made": 1, "uploads": 0, "failed_uploads": 0, "dropped_upload": False}
NO_LOGIN = {"ok": False, "why": run.NO_LOGIN, "no_login": True}
SEEN = {"ok": True, "open": True, "page": "/list", "password_page": ""}
NO_PROOF = {"ok": True, "open": False, "page": "", "password_page": ""}
BROKEN = {"ok": False, "why": "the automatic browser failed: x", "broken": True}


class Browser:
    """The automatic browser, in an app where it finds no login."""

    names = ()

    def __init__(self, **answers):
        self.asked, self.sent = set(), []
        self.answers = {
            "before": {"ok": True, "setup": False},
            "enter": NO_LOGIN,
            "use": {"ok": True, "pages_left": False, **USED},
            "visit": SEEN,
            **answers,
        }

    def do(self, command, **values):
        self.sent.append((command, values))
        return dict(self.answers.get(command, {"ok": True}))


@pytest.fixture
def visit(monkeypatch):
    monkeypatch.setattr(run, "find_setup_code", lambda run_id: SimpleNamespace(code=""))

    def start(**answers):
        browser, person = Browser(**answers), FakePerson()
        parts = SimpleNamespace(own=None, run_id="r", https=set)
        parts.wait_for = lambda asked: []
        visitor = run.ByBrowser(person, run.Recording("0123456789ab"), browser, parts)
        return visitor, browser, person

    return start


# --- Is there a proof? -------------------------------------------------------


def test_a_visitor_who_sees_what_another_one_saved_is_the_proof(visit):
    visitor, browser, person = visit()
    visitor.use_the_app()
    assert visitor.open_app == OpenApp("/list")
    assert browser.sent[-3:] == [("use", {"seconds": 90}), ("pause", {}), ("visit", {})]
    assert "sent 1 form" in visitor.used and "sent 1 form" in person.screen
    # The second visitor has a part of the recording for itself, and is no account.
    using, visiting = visitor.recording.phases[-2:]
    assert using.account and not visiting.account
    # Nobody can log out or make a second account here, so the browser is not asked to try.
    del browser.sent[:]
    stranger = visitor.second_account()
    assert visitor.log_out() == run.WITHOUT_LOGIN
    assert visitor.come_back_as_a_stranger(stranger) == stranger
    assert stranger == run.not_tested(run.WITHOUT_LOGIN)
    assert not browser.sent


@pytest.mark.parametrize(
    "answers", [{"visit": NO_PROOF}, {"visit": BROKEN}, {"use": BROKEN}, {"pause": BROKEN}]
)
def test_without_the_proof_it_stops_as_before(visit, answers):
    visitor, _, _ = visit(**answers)
    with pytest.raises(run.CannotEnter) as problem:
        visitor.use_the_app()
    assert str(problem.value) == run.NO_LOGIN
    assert visitor.open_app is None and not visitor.used


@pytest.mark.parametrize("why", [run.NO_LOGIN, run.CAPTCHA, "could not log in"])
def test_if_there_can_be_a_login_nobody_looks_further(visit, why):
    visitor, browser, _ = visit(enter={"ok": False, "why": why})
    with pytest.raises(run.CannotEnter):
        visitor.use_the_app()
    assert "use" not in dict(browser.sent)


def test_an_app_with_a_login_is_used_as_before(visit):
    visitor, browser, _ = visit(enter={"ok": True})
    visitor.use_the_app()
    assert browser.sent[-1] == ("use", {})
    assert visitor.open_app is None


# --- What is tested then -----------------------------------------------------


@pytest.fixture
def open_run(web, whole_run, monkeypatch):  # noqa: F811
    """A complete run on an app where a visitor saw our text on `/list`."""
    monkeypatch.setattr(run.ByBrowser, "open_app", OpenApp("/list"))
    web.pages.update({"/list": CANARY, "/metrics": "# TYPE process_cpu counter\nprocess_cpu 1\n"})
    opened = [get("/list", canary_received=True), get("/files/a.txt"), get("/metrics")]
    whole_run.recording.split = lambda: {BEFORE: [get("/")], ALICE: opened}
    return whole_run


def test_an_app_without_a_login_is_one_finding(web, open_run):  # noqa: F811
    web.pages["/files/"] = f"<title>Index of /files/</title><a href='{CANARY}.txt'>{CANARY}.txt</a>"
    built, browser, screen = open_run()
    found = {finding.check: finding for finding in built.findings}
    # Not one for each page. The other checks that need no login work as always, also for an
    # address that the browser opened itself: no other check looks at that one now.
    assert set(found) == {Check.OPEN_APP, Check.WELL_KNOWN, Check.LISTING}
    assert found[Check.OPEN_APP].verdict == Verdict.REVIEW
    assert found[Check.OPEN_APP].paths == ["/list"]
    assert not browser.asked
    why = f"not tested: {run.WITHOUT_LOGIN}"
    assert {built.logout, built.logins, built.sign_up, built.other_accounts} == {why}
    assert built.login_by_header == why
    assert built.found and built.incomplete and built.canary_seen
    assert "Trying to get in with a header" not in screen


def test_a_proxy_that_stops_later_does_not_hide_the_finding(open_run):
    open_run.replayer.proxy_runs = lambda: False
    open_run.replayer.url = "http://127.0.0.1:9"
    built, _, _ = open_run()
    assert [finding.check for finding in built.findings] == [Check.OPEN_APP]
    assert built.not_complete


# --- The report --------------------------------------------------------------


def open_report(page="/list", password_page="", **options):
    return report(open_app=OpenApp(page, password_page), **options)


@pytest.mark.parametrize("write", [to_text, to_markdown])
def test_the_report_says_what_to_do_if_there_is_a_login(write):
    text = " ".join(write(open_report()).replace("\\", "").split())
    assert "0 confirmed findings and 1 to review" in text
    assert "We found no login" in text
    assert "If this app does have a login, use --user and --password, or --manual" in text
    assert f"open {URL}/list in a private window" in text
    assert "curl" not in text
    # These would be wrong, or say that more was tested than we did.
    for wrong in ("Nothing found", "requests we tested", "Careful: nothing behind", "a password"):
        assert wrong not in text


@pytest.mark.parametrize("write", [to_text, to_markdown, to_json])
def test_a_page_that_may_turn_a_login_on_is_named(write):
    text = " ".join(write(open_report(password_page="/settings")).split())
    assert "field for a password. Maybe you can turn a login on there" in text
    assert "/settings" in text


def test_a_secret_in_the_address_stays_out_of_the_report():
    code = "k3Jd92XaLq0PzR7t"
    built = open_report(f"/{code}/list?token=t0k", f"/{code}/settings", setup_code=code)
    for write in (to_text, to_markdown, to_json):
        assert code not in write(built) and "t0k" not in write(built)


def test_another_part_of_the_app_is_opened_on_its_own_address():
    [finding] = open_report("http://localhost:8000/list").findings
    assert finding.steps.startswith("start the app yourself, open http://localhost:8000/list")


# --- Comparing ---------------------------------------------------------------


def test_two_runs_without_a_login_are_the_same(saved):  # noqa: F811
    new, same, gone, not_tested = difference(saved(open_report("/list")), open_report("/all"))
    assert (new, same, gone, not_tested) == ([], ["/all"], [], [])


def test_it_is_only_gone_if_our_text_is_behind_a_login_now(saved):  # noqa: F811
    old = saved(open_report())
    behind = {"login_headers": LoginHeaderCheck(tried=2)}
    assert difference(old, report([FINE], **behind))[2] == ["/list"]
    assert difference(old, report([FINE], others=others()))[2] == ["/list"]
    for built in (
        report([FINE], login_headers=LoginHeaderCheck(not_tested="no page")),
        report([LEAK, FINE], **behind),  # a part of it is still open
        report([FINE], **behind, crashed=["db"]),
    ):
        assert difference(old, built)[3] == ["/list"]


def test_an_earlier_run_that_saw_no_private_page_does_not_blame_an_update(saved, tmp_path):  # noqa: F811
    behind = report([FINE], login_headers=LoginHeaderCheck(tried=2))
    assert Check.OPEN_APP not in saved(behind).not_done
    unknown = report([FINE], login_headers=LoginHeaderCheck(not_tested="no page"))
    assert Check.OPEN_APP in saved(unknown).not_done
    # A header that works is no proof that our text was closed without one, but it was: that check
    # leaves out pages that open without it.
    header = report([FINE], login_headers=LoginHeaderCheck(place=FROM_HERE, tried=2))
    assert Check.OPEN_APP not in saved(header).not_done
    path = tmp_path / "old.json"
    path.write_text(json.dumps({**json.loads(to_json(behind)), "crashed": ["db"]}))
    assert Check.OPEN_APP in load_report(path).not_done


# --- A whole run with the automatic browser ----------------------------------


@pytest.fixture
def run_list(tmp_path):
    def _run(person=None, **changes):
        server = OPEN_LIST
        for name, value in changes.items():
            server = server.replace("\n\n\nclass", f"\n{name} = {value!r}\n\n\nclass", 1)
        (tmp_path / "server.py").write_text(server)
        app = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
        app |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
        path = tmp_path / "docker-compose.yml"
        path.write_text(json.dumps({"services": {"things": app}}))
        person = person or FakePerson(interactive=False)
        return run_app(path, person, Options(output=tmp_path))

    return _run


@pytest.mark.docker
def test_a_real_app_without_a_login_is_one_finding(run_list, saved):  # noqa: F811
    built = run_list()
    [found] = built.findings
    assert (found.check, found.verdict, found.paths) == (Check.OPEN_APP, Verdict.REVIEW, ["/list"])
    # The checks that need no login still did their work.
    assert "/metrics" in {page.path for page in built.pages}
    assert not built.not_complete and not built.crashed
    assert built.logout == built.other_accounts == f"not tested: {run.WITHOUT_LOGIN}"
    old = saved(built)
    new, same, _, _ = difference(old, run_list())
    assert (new, same) == ([], ["/list"])


@pytest.mark.docker
def test_a_real_app_that_shows_each_visitor_their_own_things_is_no_finding(run_list, tmp_path):
    with pytest.raises(SandboxError, match=run.NO_LOGIN):
        run_list(APART=True)
    assert not (tmp_path / "unlatched-report.json").exists()


@pytest.mark.docker
@pytest.mark.parametrize("saves", [False, True])
def test_what_a_visitor_saved_is_not_what_the_user_saved(run_list, saves):
    """Our browser saves something as a visitor, sees a sign of a login, and the user goes on."""

    def log_in_and_look(url):
        with httpx.Client(base_url=url, cookies={"session": "of-the-user"}) as browser:
            seen.append(browser.get("/list").text)
            if saves:
                name = person.screen.rpartition("Create something and name it ")[2].split()[0]
                browser.post("/items", data={"item": name})
                seen.append(browser.get("/list").text)

    seen = []
    person = FakePerson(steps=[lambda url: httpx.get(url), log_in_and_look])
    built = run_list(person, MORE="<a href=/me>My profile</a>")
    assert "unlatched-" in seen[0]  # what our browser saved is still there
    verdicts = {page.path: page.result for page in built.pages if page.check == Check.LOGGED_OUT}
    assert verdicts == {"/list": (Verdict.CONFIRMED if saves else Verdict.REVIEW).value}


# --- In someone's own browser ------------------------------------------------


def test_someone_without_a_login_page_hears_what_to_do():
    person = FakePerson()
    recording = SimpleNamespace(
        start=lambda *_: None, current=lambda: [], phases=[SimpleNamespace(name="x")]
    )
    visitor = run.ByHand(person, recording, 4000, CANARY)
    visitor.use_the_app()
    first, second = person.screen.split("Step 2 of 3")
    assert "No login page? Then open the start page" in " ".join(first.split())
    assert "has no login" in second
    visitor.log_out()
    assert "has no login" in person.screen.split("Step 3 of 3")[1]
