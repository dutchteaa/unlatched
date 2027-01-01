"""The browser when a coding agent decides what happens, one action at a time. See driver.py."""

import inspect
import ipaddress
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import CANARY, start

from unlatched import automatic, browser, driver, sandbox
from unlatched.automatic import AutomaticBrowser, is_answer
from unlatched.driver import Driver, part_of
from unlatched.record import load_recording

APPS = Path(__file__).parent / "apps"
LEAKY = APPS / "leaky" / "docker-compose.yml"
TIGHT = APPS / "tight" / "docker-compose.yml"
BASE = "http://127.0.0.1:4000"


class Element:
    """One button, link or field. `broken` is the error that Playwright gives for it."""

    def __init__(self, label="", href=None, hint="", kind="text", name="", broken=""):
        self.info = {"label": label, "href": href, "hint": hint, "kind": kind, "name": name}
        self.broken, self.used = broken, []

    first = property(lambda self: self)

    def count(self):
        return 1

    def evaluate(self, script, hosts):
        return self.info

    def click(self):
        self.used.append("click")

    def fill(self, text):
        if self.broken:
            raise RuntimeError(self.broken)
        self.used.append(text)


class FakeVisitor(browser.Visitor):
    """A visitor on a page with these elements. Their refs are e1, e2, and so on."""

    def __init__(self, *elements, guest=None):
        self.elements, self.opened, self.pressed = elements, [], []
        self.base, self.places, self.canary = BASE, {BASE}, CANARY
        self.user, self.email, self.password = "unlatched", "unlatched@example.com", "ours-1"
        self.common_logins = [["admin", "admin"]]
        self.names, self.new, self.guest = [], False, guest
        self.uploads = self.failed_uploads = 0
        self.gets_in, self.looked_around = True, False
        self.sent = []  # to the browser itself
        session = SimpleNamespace(send=self.sent.append)
        self.context = SimpleNamespace(
            close=lambda: None, new_cdp_session=lambda page: session, new_page=lambda: "a new tab"
        )
        self.page = SimpleNamespace(
            url=f"{BASE}/",
            locator=self.locator,
            keyboard=SimpleNamespace(press=self.pressed.append),
            aria_snapshot=lambda mode: "- main",
            title=lambda: "App",
            is_closed=lambda: False,
            frames=[],
        )

    def locator(self, selector):
        number = re.fullmatch(r"aria-ref=e(\d+)", selector)
        if selector == ":focus":
            return self.elements[0]
        if number and int(number[1]) <= len(self.elements):
            return self.elements[int(number[1]) - 1]
        return SimpleNamespace(count=lambda: 0)

    def fields(self, root=None):
        return [({**e.info, "visible": True}, e) for e in self.elements]

    def is_sign_up(self):
        return self.new

    def settle(self, page=None):
        pass

    def open(self, address, page=None):
        self.opened.append(address)
        self.page.url = address
        return True

    def someone_else(self):
        return self.guest

    def let_in(self, with_password, new_account=False):
        return self.gets_in

    def look_around(self):
        self.looked_around = True


def act(driven, action, ref="", text=""):
    answer = driven.act(action, ref, text)
    assert is_answer("act", answer)
    return answer["problem"]


def guest_of(owner, *elements):
    guest = owner.guest = FakeVisitor(*elements)
    guest.user, guest.email, guest.password = "guest1", "guest1@example.com", "theirs-1"
    return guest


# --- What an agent can't do -------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "https://example.com/",
        "//example.com/",
        "file:///etc/passwd",
        f"view-source:{BASE}/",
        "javascript:alert(1)",
        "java\nscript:alert(1)",
        "http://127.0.0.1:4001/",
        # A browser goes to example.com here, and Python thinks that this is a name to log in with.
        r"http://example.com\@127.0.0.1:4000/",
        "/__unlatched__/canary.txt",
        "/%5F_unlatched%5f_/canary.txt",
        "/notes/../__unlatched__/canary.txt",
        "/notes/%2e%2e/__unlatched__/canary.txt",
    ],
)
def test_an_agent_only_opens_pages_of_the_app(address):
    visitor = FakeVisitor()
    assert act(Driver(visitor), "goto", text=address) == driver.NOT_THE_APP
    assert not visitor.opened


def test_an_agent_opens_a_page_in_the_same_way_as_a_link_on_the_start_page():
    visitor = FakeVisitor()
    for address in ("/notes", "notes", f"{BASE}/notes"):
        assert act(Driver(visitor), "goto", text=address) == ""
    assert visitor.opened == [f"{BASE}/notes"] * 3


@pytest.mark.parametrize("address", ["/logout", "/?do=logout", "/#/sign-out", "/log%6Fut"])
def test_an_agent_does_not_log_out_by_address_in_the_middle_of_the_checks(address):
    visitor = FakeVisitor()
    driven = Driver(visitor)
    assert act(driven, "goto", text=address) == driver.NOT_YET
    assert not visitor.opened
    driven.back()
    assert act(driven, "goto", text=address) == ""


@pytest.mark.parametrize(
    "element",
    [
        {"label": "Log out"},
        {"label": "Abmelden"},
        {"label": "Bye", "href": f"{BASE}/logout"},
        {"hint": "icon log out"},
    ],
)
def test_an_agent_does_not_press_log_out_in_the_middle_of_the_checks(element):
    button = Element(**element)
    visitor = FakeVisitor(button)
    driven = Driver(visitor)
    assert act(driven, "click", "e1") == driver.NOT_YET
    assert act(driven, "press", text="Enter") == driver.NOT_YET  # it has the focus
    assert not button.used and not visitor.pressed
    driven.back()
    assert act(driven, "click", "e1") == ""
    assert act(driven, "press", text="Enter") == ""
    assert button.used and visitor.pressed


def test_the_agent_hears_that_a_button_without_words_logged_it_out():
    button = Element()
    visitor = FakeVisitor(button)
    button.click = lambda: setattr(visitor, "asked_out", True)
    driven = Driver(visitor)
    assert act(driven, "click", "e1") == driver.MAYBE_OUT
    assert act(driven, "press", text="Tab") == ""  # only once
    driven.back()
    assert act(driven, "click", "e1") == ""
    assert visitor.asked_out


@pytest.mark.parametrize("ref", ["", "e", "12", "f1", "e1 >> body", "e1\n", "[ref=e1]"])
def test_a_ref_is_never_another_way_to_find_something(ref):
    button = Element("Save")
    assert act(Driver(FakeVisitor(button)), "click", ref) == driver.BAD_REF
    assert not button.used


def test_a_ref_that_is_gone_an_unknown_key_and_an_unknown_action_are_only_a_problem():
    driven = Driver(FakeVisitor(Element("Save")))
    assert act(driven, "click", "e2") == act(driven, "fill", "f1e3", "x") == driver.GONE
    assert "the keys are Enter" in act(driven, "press", text="Control+W")
    assert "the actions are" in act(driven, "evaluate", "e1", "1 + 1")


def test_an_error_does_not_repeat_what_the_agent_filled_in():
    error = 'Locator.fill: no "hunter2" here.\nCall log:\n  - fill("hunter2")'
    problem = act(Driver(FakeVisitor(Element(broken=error))), "fill", "e1", "hunter2")
    assert problem == 'Locator.fill: no "..." here.'
    long = Element(broken="x" * 5000)
    assert len(act(Driver(FakeVisitor(long)), "fill", "e1", "a")) == 300


def test_an_app_that_answers_with_an_error_is_a_problem():
    visitor = FakeVisitor()
    visitor.status = 502
    assert "502" in act(Driver(visitor), "goto", text="/")
    visitor.open = lambda address: False
    assert act(Driver(visitor), "goto", text="/") == driver.DID_NOT_OPEN


@pytest.fixture
def upload():
    """A page with a button for a file, as the agent and the browser see it."""
    button = Element("Choose File", kind="file")
    visitor = FakeVisitor(button, Element("Save"))
    visitor.canary_file = lambda picture: {"name": f"{CANARY}.txt", "buffer": b""}
    window = SimpleNamespace(set_files=lambda file: None, element=None)
    button.click = lambda: visitor.choose_files(window)
    return Driver(visitor), visitor, window


def test_the_agent_hears_that_we_chose_a_file(upload):
    # The page doesn't show that by itself.
    driven, _, _ = upload
    for ref, chosen in (("e2", False), ("e1", True), ("e2", False)):
        answer = driven.act("click", ref)
        assert is_answer("act", answer)
        assert (answer["file"], answer["problem"]) == (chosen, "")


@pytest.mark.parametrize("why", ["refused before", "broken"])
def test_the_agent_hears_that_we_chose_no_file(upload, why):
    driven, visitor, window = upload
    if why == "broken":
        window.set_files = None
    else:
        visitor.no_files_at = {(None, False), (None, True)}
    answer = driven.act("click", "e1")
    assert (answer["file"], answer["problem"]) == (False, driver.NO_FILE)
    assert driven.act("click", "e2")["problem"] == ""


# --- The page ---------------------------------------------------------------


def test_an_agent_can_read_a_long_page_in_parts():
    page = "\n".join(f"- line {number} " + "x" * (number % 90) for number in range(1000))
    start, parts = 0, []
    while True:
        part, left = part_of(page, start)
        assert 0 < len(part) <= driver.MAX_SNAPSHOT
        parts.append(part)
        start = 1000 - left
        if not left:
            break
    assert "\n".join(parts) == page and len(parts) > 3


def test_one_endless_line_does_not_hide_the_lines_after_it():
    page = f"- first\n{'x' * 50_000}\n- last"
    assert part_of(page, 0) == ("- first", 2)
    assert part_of(page, 1) == ("x" * driver.MAX_SNAPSHOT, 1)
    assert part_of(page, 2) == ("- last", 0)
    assert part_of(page, 3) == part_of("", 0) == ("", 0)
    assert part_of("x" * driver.MAX_SNAPSHOT, 0) == ("x" * driver.MAX_SNAPSHOT, 0)


def test_a_page_that_can_not_be_read_is_no_broken_browser():
    visitor = FakeVisitor()

    def fail(mode):
        raise RuntimeError("Page.aria_snapshot: Timeout 4000ms exceeded.\nCall log:")

    visitor.page.aria_snapshot = fail
    answer = Driver(visitor).look()
    assert is_answer("look", answer)
    assert (answer["page"], answer["problem"]) == ("/", driver.STUCK)
    assert visitor.page == "a new tab"

    visitor = FakeVisitor()
    visitor.page.aria_snapshot, visitor.page.is_closed = fail, lambda: True
    with pytest.raises(RuntimeError):
        Driver(visitor).look()


# --- Accounts ---------------------------------------------------------------


def test_a_well_known_password_is_not_for_a_new_account():
    field = Element(kind="password", name="password")
    visitor = FakeVisitor(field)
    visitor.new = True
    assert act(Driver(visitor), "fill", "e1", "admin") == driver.WELL_KNOWN
    assert not field.used
    visitor.new = False  # a login that came with the app
    assert act(Driver(visitor), "fill", "e1", "admin") == ""
    assert field.used == ["admin"] and visitor.login_page == "/"


def test_the_names_of_the_account_are_remembered_for_the_last_check():
    field, secret = Element(name="name"), Element(kind="password", name="password")
    visitor = FakeVisitor(field)
    driven = Driver(visitor)
    for text in ("A search", CANARY, "unlatched", "unlatched"):
        act(driven, "fill", "e1", text)
    assert visitor.known_as() == ["unlatched"]
    shown = Element(name="Show password")  # with a button for that, it is in a normal field
    visitor.elements = field, secret, Element(kind="textarea"), shown, Element(name="Setup code")
    for text in ("owner", CANARY, ""):
        act(driven, "fill", "e1", text)
    for ref in ("e2", "e3", "e4", "e5"):
        assert act(driven, "fill", ref, "hunter2") == ""
    assert visitor.known_as() == ["unlatched", "owner"]


def test_someone_else_only_gets_to_what_the_app_shows():
    owner = FakeVisitor(Element("Next"))
    guest_of(owner, Element("Next"))
    driven = Driver(owner)
    owner.page.url = f"{BASE}/join?step=1"
    act(driven, "click", "e1")
    # Only where account 1 ended up, and that can be a page of its own.
    owner.page.url = f"{BASE}/people/1"
    act(driven, "goto", text="/")
    owner.use = lambda: {"ok": True}
    driven.use()
    owner.page.url = f"{BASE}/notes/1"
    act(driven, "click", "e1")

    assert is_answer("someone else", driven.someone_else())
    for address in ("/people/1", "/notes/1", "/join?step=2", "/?page=notes"):
        assert act(driven, "goto", text=address) == driver.NOT_BY_ITSELF
    for address in ("/", "", "/join", "/join?step=1"):
        assert act(driven, "goto", text=address) == ""
    driven.back()
    assert act(driven, "goto", text="/notes/1") == ""


def test_a_second_account_needs_our_name_and_password():
    owner = FakeVisitor()
    secret = Element(kind="password", name="password")
    guest = guest_of(owner, Element(name="name"), secret)
    driven = Driver(owner)
    driven.someone_else()
    for password in (owner.password, "admin", "another"):
        assert act(driven, "fill", "e2", password) == driver.NOT_OURS
    assert not secret.used
    guest.page.url = f"{BASE}/join"
    guest.new = True
    act(driven, "fill", "e1", "guest1")
    act(driven, "fill", "e2", guest.password)
    guest.page.url, guest.new = f"{BASE}/login", False
    act(driven, "fill", "e2", guest.password)

    answer = driven.someone_else_done()
    assert is_answer("someone else done", answer)
    assert answer["sign_up"] == "a second visitor could create an account"
    assert answer["sign_up_page"] == "/join"
    assert guest.looked_around and driven.now is owner


@pytest.mark.parametrize(
    ("name", "state", "why"),
    [
        ("someone", {}, "nobody signed up with the name that we made up"),
        ("guest1", {"app_failed": True}, "the app answered with an error"),
        ("guest1", {"unclear": True}, "the app did not show if it made a second account"),
        (
            *("guest1", {}),
            "the second account did not get in, and maybe the app doesn't allow one",
        ),
    ],
)
def test_an_agent_that_did_not_get_in_says_nothing_about_the_sign_up(name, state, why):
    owner = FakeVisitor()
    guest = guest_of(owner, Element(name="name"), Element(kind="password"))
    guest.gets_in = name != "guest1"
    vars(guest).update(state)
    driven = Driver(owner)
    driven.someone_else()
    act(driven, "fill", "e1", name)
    answer = driven.someone_else_done()
    assert is_answer("someone else done", answer)
    assert (answer["sign_up"], answer["no_sign_up"]) == ("", f"not tested: {why}")
    assert not guest.looked_around and driven.now is owner


def test_without_a_second_account_there_is_nothing_to_say():
    answer = Driver(FakeVisitor()).someone_else_done()
    assert is_answer("someone else done", answer)
    assert answer["no_sign_up"].startswith("not tested: ")


def test_the_reasons_for_a_logout_are_the_same_as_without_an_agent():
    leave = inspect.getsource(browser.Visitor.leave)
    visitor = FakeVisitor()
    driven = Driver(visitor)
    reasons = set()
    for still_in, asked_out in ((None, True), (True, False), (True, True)):
        visitor.logged_in, visitor.asked_out = lambda answer=still_in: answer, asked_out
        answer = driven.left()
        assert not answer["ok"] and f'"{answer["why"]}"' in leave
        reasons.add(answer["why"])
    assert len(reasons) == 3
    visitor.logged_in = lambda: False
    assert driven.left() == {"ok": True}


def test_files_are_counted_as_in_the_rest_of_the_run():
    visitor = FakeVisitor()
    visitor.uploads, visitor.accepted, visitor.failed_uploads = 5, 3, 1
    answer = Driver(visitor).uploads()
    assert is_answer("uploads", answer)
    assert answer == {"ok": True, "uploads": 3, "failed_uploads": 3, "dropped_upload": False}


def test_the_files_from_before_the_login_are_loaded_again_in_the_app():
    visitor = FakeVisitor()
    visitor.kept = {f"{BASE}/app.css": {"body": b""}}
    visitor.use = lambda seconds: {"ok": True, "seconds": seconds, "kept": visitor.kept}
    assert Driver(visitor).use(seconds=5) == {"ok": True, "seconds": 5, "kept": {}}
    assert visitor.sent == ["Network.clearBrowserCache"]


def test_the_agent_hears_it_if_files_can_still_come_from_the_cache():
    visitor = FakeVisitor()

    def fail(page):
        raise RuntimeError("no session")

    visitor.context.new_cdp_session = fail
    visitor.use = lambda: {"ok": True}
    with pytest.raises(RuntimeError):  # `main` makes this the answer
        Driver(visitor).use()


# --- What we believe from the container -------------------------------------

PAGE = {"ok": True, "page": "/", "title": "", "snapshot": "", "problem": "", "left": 0}
UPLOADS = {"ok": True, "uploads": 1, "failed_uploads": 0, "dropped_upload": False}
USED = {**UPLOADS, "pages": 2, "made": 1, "pages_left": False}


@pytest.mark.parametrize(
    ("command", "answer", "fits"),
    [
        *((command, PAGE, True) for command in ("look", "act", "back")),
        ("look", {**PAGE, "names": ["owner"]}, True),
        ("look", {**PAGE, "left": "0"}, False),
        ("act", {**PAGE, "snapshot": ["- main"]}, False),
        ("act", {**PAGE, "more": "text"}, False),
        ("act", {**PAGE, "file": True}, True),
        ("act", {**PAGE, "file": "a.txt"}, False),
        ("use", USED, True),
        ("use", {**USED, "opened": ["/", "/notes"]}, True),
        ("use", {**USED, "opened": "/"}, False),
        ("use", {**USED, "opened": ["/", 5]}, False),
        ("back", {"ok": True}, False),
        ("inside", {"ok": True, "inside": True}, True),
        ("inside", {"ok": True, "inside": "yes"}, False),
        ("someone else", PAGE, False),
        ("someone else", {**PAGE, "user": "a", "email": "b", "password": "c"}, True),
        ("someone else done", {"ok": True, "sign_up": ""}, False),
        ("uploads", UPLOADS, True),
        ("uploads", {**UPLOADS, "uploads": True}, False),
        ("left", {"ok": True}, True),
        ("left", {"ok": False, "why": "we could not log out"}, True),
        ("left", {"ok": False}, False),
    ],
)
def test_an_answer_with_another_shape_is_not_from_our_script(command, answer, fits):
    assert is_answer(command, answer) is fits


@pytest.fixture
def command(tmp_path, monkeypatch):
    """The command that starts the container."""
    monkeypatch.setattr(automatic, "download_packages", lambda: "/packages")
    monkeypatch.setattr(automatic, "proxy_address", lambda run_id: "192.0.2.80")
    monkeypatch.setattr(automatic, "run_dir", lambda run_id: tmp_path)
    monkeypatch.setattr(automatic.sandbox, "secret", lambda run_id: "secret")
    address = ipaddress.ip_interface("192.0.2.53/24")
    monkeypatch.setattr(automatic.sandbox, "dns_address", lambda run_id: address)
    return lambda **options: AutomaticBrowser("0123456789ab", 4000, CANARY, **options).command


def test_without_an_agent_the_container_is_the_same_as_always(command):
    source = Path(browser.__file__).parent
    proxies = [
        *("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "FTP_PROXY", "ftp_proxy"),
        *("ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"),
    ]
    assert command() == [
        *("docker", "run", "--rm", "--interactive", "--name", "unlatched-0123456789ab-browser"),
        *("--label", "dev.unlatched.run=0123456789ab"),
        *("--network", f"unlatched-0123456789ab_{automatic.APP_NETWORK}"),
        *("--dns", "192.0.2.53", "--dns-search", "."),
        *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
        *("--memory", "2g", "--shm-size", "512m", "--pull", "never"),
        *("--pids-limit", "4096", "--oom-score-adj", "1000", "--log-driver", "none"),
        *("--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp"),
        *("--env", "PYTHONPATH=/unlatched/packages"),
        *(part for name in proxies for part in ("--env", f"{name}=")),
        *("--volume", f"{source}/browser.py:/unlatched/browser.py:ro"),
        *("--volume", "/packages:/unlatched/packages:ro"),
        *(automatic.IMAGE, "python3", "/unlatched/browser.py"),
    ]


def test_an_agent_gets_a_container_with_the_same_limits(command):
    usual, driven = command(), command(driven=True)
    mount = usual.index(f"{automatic.SCRIPT}:/unlatched/browser.py:ro")
    path = usual.index("PYTHONPATH=/unlatched/packages")
    assert driven == [
        *(*usual[:path], "PYTHONPATH=/unlatched/packages:/unlatched", *usual[path + 1 : mount]),
        f"{automatic.SCRIPT}:/unlatched/unlatched/browser.py:ro",
        *("--volume", f"{automatic.DRIVER}:/unlatched/unlatched/driver.py:ro"),
        *(*usual[mount + 1 : -1], "-m", "unlatched.driver"),
    ]


# --- In the real browser ----------------------------------------------------


class Agent:
    """Finds everything by the words on the page, like a real one."""

    def __init__(self, browser):
        self.browser, self.page = browser, {}
        self.me = {"user": "unlatched", "password": browser.password}

    def do(self, command, **values):
        answer = self.browser.do(command, **values)
        assert answer["ok"], answer
        if "snapshot" in answer:
            self.page = answer
        return answer

    def ref(self, words):
        found = re.search(rf"{re.escape(words)}.*?\[ref=(\w+)\]", self.page["snapshot"])
        assert found, f"no {words} in:\n{self.page['snapshot']}"
        return found[1]

    def act(self, action, words="", text=""):
        ref = self.ref(words) if words else ""
        return self.do("act", action=action, ref=ref, text=text)["problem"]

    def sign_up(self):
        assert self.act("goto", text="/") == ""
        assert self.act("click", 'link "Sign up"') == ""
        fields = {"Name": self.me["user"], "Email": "mail@example.com"}
        fields |= dict.fromkeys(("Password", "Repeat password"), self.me["password"])
        for name, text in fields.items():
            assert self.act("fill", f'textbox "{name}"', text) == ""
        assert self.act("click", "checkbox") == ""
        assert self.act("click", 'button "Create account"') == ""

    def log_in(self):
        assert self.act("fill", 'textbox "Name"', self.me["user"]) == ""
        assert self.act("fill", 'textbox "Password"', self.me["password"]) == ""
        assert self.act("press", text="Enter") == ""
        if "Next" in self.page["snapshot"]:
            assert self.act("click", 'button "Next"') == ""


def agent_on(run_id, app, entry="notes"):
    port = int(start(run_id, app, entry=(entry, 8000)).rpartition(":")[2])
    return AutomaticBrowser(run_id, port, CANARY, driven=True)


@pytest.mark.docker
def test_an_agent_uses_the_app_with_two_accounts(run_id):
    with agent_on(run_id, LEAKY) as visitor:
        agent = Agent(visitor)
        assert not agent.do("inside")["inside"]
        agent.sign_up()
        assert not agent.do("inside")["inside"]  # here you still have to log in
        agent.do("look")
        agent.log_in()
        assert "Welcome unlatched" in agent.page["snapshot"]
        assert agent.do("inside")["inside"]
        assert visitor.names == ["unlatched", "mail@example.com"]
        before = agent.do("use")
        assert before["made"] and before["uploads"]
        assert {"/", "/files (sent something)"} <= {*before["opened"]}
        assert agent.do("uploads")["uploads"] == before["uploads"]
        assert agent.act("goto", text="/files") == ""
        assert agent.act("click", 'button "Choose File"') == ""
        assert agent.page["file"]
        assert agent.act("click", 'button "Upload"') == ""
        assert not agent.page["file"]
        assert agent.do("uploads")["uploads"] == before["uploads"] + 1
        assert agent.act("goto", text="/notes/1") == ""
        assert agent.act("click", 'link "Log out"') == driver.NOT_YET

        agent.do("pause")
        agent.me = agent.do("someone else")
        assert agent.me["user"].startswith("guest")
        assert agent.act("goto", text="/notes/1") == driver.NOT_BY_ITSELF
        agent.sign_up()
        agent.log_in()
        done = agent.do("someone else done")
        assert done["sign_up"] and not done["no_sign_up"]
        assert done["sign_up_page"] == "/signup"

        agent.do("back")
        assert "Welcome unlatched" in agent.page["snapshot"]
        assert visitor.do("left") == {"ok": False, "why": "we could not log out"}
        agent.do("look")
        assert agent.act("click", 'link "Log out"') == ""
        assert "Log in" in agent.page["snapshot"]
        assert visitor.do("left") == {"ok": True}


@pytest.mark.docker
def test_a_mistake_of_the_agent_is_not_the_end(run_id):
    with agent_on(run_id, TIGHT) as visitor:
        agent = Agent(visitor)
        agent.act("goto", text="/")
        old = agent.ref('link "Sign up"')
        assert agent.act("click", 'link "Sign up"') == ""
        started = time.monotonic()
        for ref in (old, "e999", "f7e3"):
            assert agent.do("act", action="click", ref=ref)["problem"] == driver.GONE
        assert time.monotonic() - started < 3  # it doesn't wait until an old one comes back
        assert agent.act("goto", text="https://example.com/") == driver.NOT_THE_APP
        assert agent.page["page"] == "/signup"
        assert agent.act("fill", 'textbox "Password"', "admin") == driver.WELL_KNOWN
        wrong = agent.act("select", 'textbox "Name"', "a")
        assert wrong and "Call log" not in wrong
        agent.sign_up()
        agent.log_in()
        assert agent.do("inside")["inside"]
        assert agent.act("goto", text="/notes") == ""
        assert agent.act("goto", text="/files") == ""
        assert agent.do("uploads")["uploads"] == 0
        agent.act("click", 'button "Choose File"')
        agent.act("click", 'button "Upload"')
        assert f'link "{CANARY}.txt"' in agent.page["snapshot"]
        assert agent.do("uploads")["uploads"] == 1

        # Only the owner can sign up here, and the agent also never says that the app refused it.
        agent.do("pause")
        agent.me = agent.do("someone else")
        agent.sign_up()
        done = agent.do("someone else done")
        assert not done["sign_up"] and done["no_sign_up"].startswith("not tested: ")
        again = agent.do("someone else done")
        assert again["no_sign_up"] == "not tested: nobody tried to make a second account"


# The login is in a frame, the button to log out is in a web component, and a page can be very long
# or stop working. A browser can keep the files of the start page for a day.
PARTS = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORM = "<form method=post action=/login target=_top><label>Name <input name=name></label>"
FORM += "<label>Password <input name=password type=password></label><button>Go</button></form>"
HOME = '''<h1>Welcome</h1><link rel=stylesheet href=/app.css><script src=/app.js></script>
<img src=/logo.svg><script>fetch("/app.json")</script><x-menu>Log out</x-menu><script>
customElements.define("x-menu", class extends HTMLElement { constructor() { super();
  this.attachShadow({mode: "open"}).innerHTML = "<button><i><slot></slot></i></button>";
  this.onclick = () => { location = "/bye" } } })</script>'''
LONG = "".join(f"<p>Line number {n} of this page</p>" for n in range(2000)) + "<button>End</button>"
HANG = "<button onclick='for (;;) {}'>Hang</button>"
FILES = {"/app.css": "text/css", "/app.js": "text/javascript", "/logo.svg": "image/svg+xml"}
FILES |= {"/app.json": "application/json"}
SVG = "<svg xmlns='http://www.w3.org/2000/svg' width='9' height='9'/>"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        inside = "in=1" in self.headers.get("Cookie", "")
        pages = {"/form": FORM, "/long": LONG, "/hang": HANG, "/logo.svg": SVG}
        pages |= dict.fromkeys(FILES.keys() - {"/logo.svg"}, "1")
        self.answer(pages.get(self.path) or (HOME if inside else "<iframe src=/form></iframe>"))

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(303)
        self.send_header("Set-Cookie", "in=1")
        self.send_header("Location", "/")
        self.end_headers()

    def answer(self, page):
        self.send_response(200)
        self.send_header("Content-Type", FILES.get(self.path, "text/html"))
        if self.path in FILES:
            self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(page.encode())

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
"""


@pytest.fixture
def agent(run_id, tmp_path):
    (tmp_path / "server.py").write_text(PARTS)
    app = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
    service |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
    app.write_text(json.dumps({"services": {"lists": service}}))
    with agent_on(run_id, app, "lists") as visitor:
        yield Agent(visitor)


def log_in_through_the_frame(agent):
    assert agent.act("goto", text="/") == ""
    assert "- iframe" in agent.page["snapshot"]
    assert agent.act("fill", 'textbox "Name"', "unlatched") == ""
    assert agent.act("fill", 'textbox "Password"', agent.me["password"]) == ""
    assert agent.act("click", 'button "Go"') == ""
    assert agent.do("inside")["inside"]


@pytest.mark.docker
def test_an_agent_can_use_frames_web_components_and_long_pages(agent):
    agent.act("goto", text="/long")
    lines, pages = [], 0
    while True:
        lines += agent.page["snapshot"].split("\n")
        pages += 1
        if not agent.page["left"]:
            break
        agent.do("look", start=len(lines))
    assert pages > 2 and sum("Line number" in line for line in lines) == 2000
    assert agent.act("click", 'button "End"') == ""

    log_in_through_the_frame(agent)
    agent.do("look")
    assert agent.act("click", 'button "Log out"') == driver.NOT_YET


@pytest.mark.docker
def test_after_a_page_that_hangs_the_agent_can_open_another_one(agent):
    assert agent.act("goto", text="/hang") == ""
    assert agent.act("click", 'button "Hang"') == driver.STUCK
    log_in_through_the_frame(agent)


@pytest.mark.docker
def test_files_that_the_agent_already_loaded_are_in_the_recording_of_the_app_too(run_id, agent):
    def files(since):
        sent = load_recording(sandbox.recording_file(run_id))
        return sorted(e.path for e in sent if e.started > since)

    log_in_through_the_frame(agent)
    assert agent.act("goto", text="/") == ""
    before = time.time()
    assert agent.act("goto", text="/") == ""
    assert files(before) == ["/"]  # the rest comes from the cache
    agent.do("pause")
    before = time.time()
    assert agent.do("use")["pages"]
    used = files(before)
    for name in ("/app.css", "/app.js", "/app.json", "/logo.svg"):
        assert used.count(name) == 1  # and not on every page
    assert agent.do("inside")["inside"]
