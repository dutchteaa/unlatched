"""The help file ends up in public places, so what is not in it matters most."""

import contextlib
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import CANARY, FakePerson

from unlatched import sandbox
from unlatched.compose import Change, private_values
from unlatched.help import MAX_LINES, OWN_IMAGE, Facts, Private, help_text, image_name
from unlatched.replay import TimeLimit
from unlatched.run import CannotEnter, Options, _Test, run_app
from unlatched.sandbox import SandboxError

PICKY = Path(__file__).parent / "apps" / "picky"

OURS = "127.0.0.1:4000"


def private(*values, files=()):
    return Private(values, files, ours=[OURS, "localhost:3000"])


SITE = ("SITE_NAME", "Zebra Family Cloud")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Welcome to Zebra Family Cloud!", "Welcome to <SITE_NAME>!"),
        ("LOG IN TO ZEBRA FAMILY CLOUD", "LOG IN TO <SITE_NAME>"),
        # Apps shorten names, and use them in addresses.
        ("Log in to zebra", "Log in to <SITE_NAME>"),
        ("zebra-family-cloud", "<SITE_NAME>"),
        ("The ZebraWiki", "The <SITE_NAME>"),
        ("Password needs a symbol", "Password needs a symbol"),
    ],
)
def test_a_setting_in_a_text_of_the_app_is_replaced_by_its_name(text, expected):
    assert private(SITE).clean(text) == expected


@pytest.mark.parametrize(
    "value", ["p4ss w0rd!", "$%hunter2^&", "Hunter2", "ab-cd-ef-gh", "$%^&*!", "log in now"]
)
def test_nothing_of_a_password_is_left(value):
    text = private(("DB_PASSWORD", value)).clean(f"Wrong password: '{value}'.")
    assert text == "Wrong password: '<DB_PASSWORD>'."


def test_a_value_in_the_middle_of_something_else_is_found():
    secrets = private(("DB_PASSWORD", "p4ss w0rd!"), ("DOMAIN", "zebra"))
    assert secrets.clean("Thep4ss w0rd!Wiki") == "The<DB_PASSWORD>Wiki"
    # The rest of such an address is private too.
    assert secrets.clean("Go to giraffes.zebra.nl:8443/a now") == "Go to <address> now"
    assert secrets.clean("Ask zebra.nl or me@zebra.nl") == "Ask <address> or <address>"


def test_short_values_are_only_replaced_as_a_whole_word():
    secrets = private(("PIN", "x7"), ("LANG", "nl"), ("DEBUG", "true"), ("LETTER", "a"))
    assert secrets.clean("Enter x7 only in a field") == "Enter <PIN> only in a field"
    # Otherwise the text would show what the value is.
    assert secrets.clean("It is true, only a name") == "It is true, only a name"


def test_ordinary_words_of_a_login_page_stay_readable():
    secrets = private(("AUTH", "password"), ("LEVEL", "info"), ("ADMIN_USER", "zadmin"))
    assert secrets.clean("Password or email information") == "Password or email information"
    assert secrets.clean("Hello zadmin") == "Hello <ADMIN_USER>"


def test_text_from_a_copied_file_is_not_shown():
    secrets = private(files=["title: Zebra family\npassword: Hunter2\n"])
    assert secrets.clean("Zebra family: log in") == "<copied file>: log in"
    assert secrets.clean("Your password is hunter2") == "Your password is <copied file>"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Ask me@example.com", "Ask <address>"),
        ("Go to https://me:pw@cloud.example.com/a?b=c now", "Go to another server now"),
        ("Only on cloud.example.com:8443", "Only on <address>"),
        ("Not from 192.168.1.20", "Not from <address>"),
        ("Not from fe80::1", "Not from <address>"),
        ("See www.example.com/a?b=c now", "See <address> now"),
        ("Not from fe80::1c2b:3d4e:5f60:7a8b", "Not from <address>"),
        ("Your code is 482913", "Your code is <code>"),
        ("Token eyJhbGciOiJIUzI1NiJ9 expired", "Token <code> expired"),
        ("Id 0b9f3c52-7c1e-4a53-9d5e-3f1f6f0f9a11", "Id <code>"),
        (f"See http://{OURS}/help?token=abc", "See /help?token"),
    ],
)
def test_addresses_and_codes_in_a_text_are_not_shown(text, expected):
    assert private().clean(text) == expected


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (f"http://{OURS}/login?next=/a&token=s3cret", "/login?next&token"),
        (f"http://{OURS}/", "/"),
        (f"http://{OURS}", "/"),
        ("https://localhost:3000/a", "/a"),
        # Without a `=`, the name is the value.
        (f"http://{OURS}/join?s3cret", "/join?<code>"),
        (f"http://{OURS}/reset/9f86d081884c7d659a2feaa0c55ad015", "/reset/<code>"),
        (f"http://{OURS}/zebra%20family/x;id=s3cret", "/<SITE_NAME>/x"),
        (f"http://{OURS}/#/login?code=s3cret", "/#/login?code"),
        (f"http://{OURS}/#access=s3cret", "/"),
        # Another port of the app is on the localhost of the browser.
        ("http://localhost:9000/api/me", "localhost:9000/api/me"),
        ("http://localhost:zebra/", "another server"),
        (f"http://{OURS}/{'word-' * 30}", "/<code>"),
        (f"http://{OURS}/zebra-9f86d081884c", "/<code>"),
        ("https://cloud.example.com/login", "another server"),
        ("http://localhost.example.com/login", "another server"),
        ("chrome-error://chromewebdata/", "no page"),
        ("about:blank", "no page"),
        ("http://[broken", "no page"),
    ],
)
def test_only_the_path_of_an_address_is_shown(address, expected):
    assert private(SITE).address(address) == expected


def test_a_text_that_was_cut_off_does_not_end_with_a_part_of_a_secret():
    text = "word " * 39 + "Hunt"  # the browser stopped in the middle of `Hunter2`
    assert "Hunt" not in private(("PASSWORD", "Hunter2")).clean(text + "x" * (200 - len(text)))


@pytest.mark.parametrize(
    ("image", "shown"),
    [
        ("postgres:16", "postgres:16"),
        ("someone/notes:1.2", "someone/notes:1.2"),
        ("ghcr.io/someone/notes@sha256:abc", "ghcr.io/someone/notes"),
        ("registry.zebra.example/notes:1", OWN_IMAGE),
        ("nas:5000/notes", OWN_IMAGE),
        ("localhost/notes", OWN_IMAGE),
        ("NAS/private-app:1", OWN_IMAGE),
    ],
)
def test_an_image_is_only_named_if_it_comes_from_a_public_registry(image, shown):
    assert image_name(image) == shown


@pytest.mark.parametrize(
    ("image", "value", "shown"),
    [
        ("ghcr.io/heron/diary:2", "ghcr.io/heron/diary:2", OWN_IMAGE),
        ("ghcr.io/heron/diary:2", "heron", OWN_IMAGE),
        ("Heron-wiki", "heron", OWN_IMAGE),
        ("diary:2", "diary:2", OWN_IMAGE),
        # Often only the version is a setting. The name helps, and we leave the version out.
        ("ghcr.io/someone/notes:v1.2", "v1.2", "ghcr.io/someone/notes"),
        ("postgres:16", "1", "postgres:16"),
        ("postgres:16", "", "postgres:16"),
    ],
)
def test_a_value_from_the_env_file_is_never_in_the_name_of_an_image(image, value, shown):
    assert image_name(image, ["other", value]) == shown


FACTS = Facts(
    versions="unlatched 1, Docker 2, Compose 3, x86_64",
    images=[("postgres:16", "sha256:abc")],
    changed=["image", "ports", "volumes", "x-zebra"],
)


def written(*steps, reason="could not create an account or log in", secrets=None):
    return help_text(FACTS, reason, list(steps), secrets or private(SITE))


def test_the_steps_show_where_it_stopped():
    text = written(
        {"opened": f"http://{OURS}/", "status": 200, "at": f"http://{OURS}/login?next=x"},
        {"pressed": "Sign up at Zebra", "at": f"http://{OURS}/signup", "says": []},
        {
            "filled": [
                ["email", "Your mail", "our email"],
                ["password", "Zebra key", "our password"],
                ["checkbox", "News", ""],
            ]
        },
        {
            "pressed": "Create",
            "sent": [[f"http://{OURS}/api/zebra?key=1", 422]],
            "says": ["Needs a symbol", "Zebra"],
            "at": f"http://{OURS}/signup",
        },
        {"tries": "signing up", "at": f"http://{OURS}/"},
        {"fields": [["password", "Password"]], "at": f"http://{OURS}/signup"},
    )
    assert "Opened / (status 200), and was at /login?next" in text
    assert 'Pressed "Sign up at <SITE_NAME>", and was at /signup' in text
    assert 'email "Your mail" (our email), password "<SITE_NAME> key" (our password)' in text
    assert 'checkbox "News" (left alone)' in text
    assert "Now tried signing up" in text
    assert "It sent the form to /api/<SITE_NAME>?key (status 422)" in text
    assert 'The page then said: "Needs a symbol", "<SITE_NAME>"' in text
    assert 'Stopped at /signup, with these fields: password "Password"' in text
    assert "could not create an account or log in" in text
    assert "postgres:16, sha256:abc" in text
    assert "ports, volumes" in text
    assert "zebra" not in text.lower()


def test_a_form_that_the_page_did_not_send_says_so():
    at = f"http://{OURS}/setup"
    text = written(
        {"pressed": "Install", "sent": [], "says": ["One moment"], "silent": True, "at": at},
        {"pressed": "Next", "sent": [], "says": [], "at": at},
    )
    assert (
        'Pressed "Install", and was at /setup. The page sent nothing. '
        'The page then said: "One moment"'
    ) in text
    assert text.count("sent nothing") == 1


def test_an_address_that_did_not_open_says_why():
    text = written(
        {"opened": f"http://{OURS}/", "error": "net::ERR_FAILED", "at": "about:blank"},
        {
            "opened": f"http://{OURS}/a",
            "status": 403,
            "blocked": "https://zebra.example/login",
            "at": f"http://{OURS}/a",
        },
    )
    assert "Opened / (net::ERR_FAILED), and was at no page" in text
    assert "The app wanted to go to another server" in text
    assert "zebra" not in text


def test_the_reason_has_no_addresses_or_errors_of_this_computer():
    reason = "no login. Its pages also need http://localhost:9000, https://me@zebra.example/a?b=c"
    text = written(reason=reason)
    assert "no login. Its pages also need localhost:9000/, another server" in text
    for start in ("the automatic browser stopped", "the automatic browser failed"):
        text = written(reason=f"{start}: open /home/zebra/x: no such file")
        assert start in text
        assert "/home" not in text


@pytest.mark.parametrize("mark", list(",;'()<>\""))
@pytest.mark.parametrize("server", ["https://localhost:8443", "http://pictures:9000"])
def test_an_address_in_the_reason_ends_at_the_next_space(mark, server):
    secrets = private(SITE, ("STORAGE_KEY", "walrus-tusk-9"))
    address = f"{server}/fit/300x200{mark}crop/Zebra/walrus-tusk-9/logo.png"
    text = written(reason=f"no login. It needs {address}, and that does not work", secrets=secrets)
    assert "zebra" not in text.lower()
    assert "walrus" not in text
    assert ", and that does not work" in text


def test_a_long_address_in_the_reason_is_not_slow():
    started = time.process_time()
    written(reason="It needs https://localhost:8443/x," + "a" * 80_000)
    assert time.process_time() - started < 2


def test_text_of_the_app_can_not_do_anything_on_a_page():
    evil = "```\n@someone ![x](https://a.example/b.png) \x1b[31m\u202e ````` <b>"
    text = written({"pressed": evil, "at": f"http://{OURS}/", "says": [evil]})
    # Whatever comes from the app is in one block, and only our own fence can close that.
    fence = re.search(r"^(`{3,})text$", text, re.MULTILINE)[1]
    before, inside, after = re.split(rf"^{fence}(?:text)?$", text, flags=re.MULTILINE)
    assert "@someone" in inside
    assert "@" not in before + after
    assert not re.search(rf"^\s*{fence}", inside, re.MULTILINE)
    assert "\x1b" not in text
    assert "\u202e" not in text
    assert "a.example" not in text


def test_a_long_story_keeps_its_start_and_its_end():
    steps = [
        {"opened": f"http://{OURS}/page-{name}", "status": 200, "at": f"http://{OURS}/"}
        for name in (f"{a}{b}" for a in "abcdefghij" for b in "abcdefghijklmnop")
    ]
    text = written(*steps)
    assert len(text.splitlines()) <= MAX_LINES
    assert "/page-aa " in text
    assert "/page-jp " in text
    assert "/page-ee " not in text
    assert re.search(r"\d+ steps are left out", text)
    # The same step again and again is one line.
    assert written(*steps[:1] * 9).count("/page-aa ") == 1
    assert "(9 times)" in written(*steps[:1] * 9)


def test_a_long_story_keeps_the_sign_up_and_the_logins():
    at = f"http://{OURS}/"
    names = [a + b for a in "xyz" for b in "abcdef"]
    look = [{"opened": f"{at}page-{name}", "status": 200, "at": at} for name in names]

    def send(button, says):
        return [{"filled": [["email", button, "ours"]], "at": at}, pressed(button, says)]

    def pressed(button, says):
        return {"pressed": button, "sent": [], "says": [says], "at": at}

    login = [{"tries": "a well-known login"}, *look, *send("Log in", "wrong password")]
    text = written(
        *look,
        *[{"tries": "signing up"}, *look, *send("Join", "too short"), *send("Join", "not allowed")],
        *login * 8,
        {"pressed": "Menu", "at": at},
        *look,
        {"fields": [["email", "Name"]], "at": at},
    )
    for kept in ("signing up", '"Join"', "too short", "not allowed", "a well-known", "wrong pass"):
        assert kept in text
    assert "Stopped at" in text
    assert "/page-xa " in text
    assert len(text.splitlines()) <= MAX_LINES
    # The numbers show where something is left out, and in which order it went.
    numbers = [int(n) for n in re.findall(r"^  (\d+)\. ", text, re.MULTILINE)]
    left_out = [int(n) for n in re.findall(r"\.\.\. (\d+) steps are left out", text)]
    assert numbers == sorted(numbers)
    assert len(numbers) + sum(left_out) == numbers[-1]
    assert min(left_out) > 1


def test_a_story_with_a_lot_of_forms_is_still_short():
    at = f"http://{OURS}/"
    names = [a + b for a in "bcdefghijk" for b in "bcdefghijk"]
    steps = [{"filled": [["text", name, "a text"]], "at": at} for name in names]
    look = [{"opened": f"{at}{x}", "status": 200, "at": at} for x in ("page", "other")]
    text = written(*(part for step in steps for part in (step, *look)), {"fields": [], "at": at})
    assert len(text.splitlines()) <= MAX_LINES
    assert '"bb"' in text and "Stopped at" in text


# --- A whole run ------------------------------------------------------------

# Each one is somewhere else: a setting, a file, a login, and the name of the folder.
SECRETS = "zebra family cloud flamingo giraffe heron walrus pelican".split()
COMPOSE = {
    "services": {
        "web": {
            "environment": {"SITE_NAME": "Zebra Family Cloud", "MOTTO": "Flamingo-77"},
            "command": ["serve", "--key=pelican"],
        }
    }
}


@pytest.fixture
def try_to_get_in(monkeypatch, tmp_path):
    """Return a function that tries to log in with a browser that saw these steps."""

    class Browser(contextlib.nullcontext):
        user, password, names = "unlatched", "Unlatched-0a1b2c-7", []
        config = {"address": OURS}
        why = "no login"
        steps = [
            {"opened": f"http://{OURS}/", "status": 200, "at": f"http://{OURS}/?a=Flamingo-77"},
            {"filled": [["text", "Name at ZEBRA", "our name"]], "at": f"http://{OURS}/"},
            {
                "pressed": "Join Zebra",
                "says": ["heron has no Walrus-9, but Unlatched-0a1b2c-7 or pelican"],
                "at": f"http://{OURS}/giraffe-home",
            },
        ]

        def __init__(self, *args, **values):
            super().__init__(self)

        def remove(self):
            pass

    def use_the_app(self):
        if Browser.why:
            raise CannotEnter(Browser.why)

    monkeypatch.setattr("unlatched.run.AutomaticBrowser", Browser)
    monkeypatch.setattr("unlatched.run.ByBrowser.use_the_app", use_the_app)
    monkeypatch.setattr("unlatched.run.find_setup_code", lambda run_id: SimpleNamespace(code=""))
    monkeypatch.setattr("unlatched.run.ByHand", lambda *args: SimpleNamespace(use_the_app=print))
    monkeypatch.setattr(_Test, "explain_crashes", lambda self: [])
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: True)
    monkeypatch.setattr(sandbox, "versions", lambda: "unlatched 1, Docker 2")
    monkeypatch.setattr(sandbox, "image_digest", lambda image: "sha256:abc")
    monkeypatch.setattr(sandbox, "was_downloaded", lambda image: "home" not in image)

    def get_in(output, why="no login", interactive=False, images=None, **more):
        Browser.why = why
        person = FakePerson(interactive=interactive)
        options = Options(login=("heron", "Walrus-9"), output=output)
        images = images or {"web": ("giraffe-home-web", "sha256:123")}
        parts = SimpleNamespace(own=None, places={}, container_ports={}, way_out=lambda: None)
        parts.replayer = SimpleNamespace(limit=TimeLimit(), check_proxy=lambda: None)
        private = [*private_values(COMPOSE), ("folder", "giraffe-home")]
        test = _Test(
            *(person, "0123456789ab", 4000, CANARY, options, [], [], images, parts),
            private=private,
            **more,
        )
        test.changes = [Change("web", "volumes", "/home/giraffe is not mounted")]
        with contextlib.ExitStack() as stack:
            test.get_in(stack)
        return person

    return get_in


def test_a_failed_login_leaves_a_file_that_can_be_shared(try_to_get_in, tmp_path):
    with pytest.raises(SandboxError, match="could not get in: no login"):
        try_to_get_in(tmp_path)
    text = (tmp_path / "unlatched-help.md").read_text()
    for secret in SECRETS:
        assert secret not in text.lower()
    assert "0a1b2c" not in text
    assert 'Pressed "Join <SITE_NAME>", and was at /<folder>' in text
    assert "<login> has no <login>, but <our password> or <command>" in text
    assert "built with docker compose build, sha256:abc" in text
    assert "compose file: volumes" in text


def test_the_name_of_an_image_of_someone_is_not_in_the_file(try_to_get_in, tmp_path):
    names = ("smith-wiki", "ghcr.io/heron/diary", "home-made", "postgres:16")
    images = {name: (name, name) for name in names}
    with pytest.raises(SandboxError):
        try_to_get_in(tmp_path, images=images, self_built={"smith-wiki"}, test_values=["heron"])
    text = (tmp_path / "unlatched-help.md").read_text()
    assert "postgres:16, sha256:abc" in text
    assert "built with docker compose build, sha256:abc" in text
    assert text.count(f"{OWN_IMAGE}, sha256:abc") == 2
    for private_name in ("smith", "heron", "diary", "home-made"):
        assert private_name not in text


def test_a_person_who_takes_over_gets_the_file_too(try_to_get_in, tmp_path):
    screen = try_to_get_in(tmp_path, interactive=True).screen
    assert (tmp_path / "unlatched-help.md").exists()
    assert "Read it before you share it" in screen
    assert "https://unlatched.dev/docs/questions/#the-browser-cant-log-in-what-now" in screen
    assert "issues/new?template=bug.yml" in (tmp_path / "unlatched-help.md").read_text()


def test_a_help_file_that_can_not_be_saved_does_not_hide_the_problem(
    try_to_get_in, tmp_path, monkeypatch
):
    not_a_folder = tmp_path / "file"
    not_a_folder.touch()
    with pytest.raises(SandboxError, match="could not get in: no login"):
        try_to_get_in(not_a_folder)
    assert "Could not save" in try_to_get_in(not_a_folder, interactive=True).screen

    def no_docker():
        raise SandboxError("docker is gone")

    monkeypatch.setattr(sandbox, "versions", no_docker)
    with pytest.raises(SandboxError, match="could not get in: no login"):
        try_to_get_in(tmp_path)


def test_a_run_that_gets_in_makes_no_help_file(try_to_get_in, tmp_path):
    try_to_get_in(tmp_path, why="")
    assert not list(tmp_path.iterdir())


@pytest.mark.docker
@pytest.mark.parametrize("login", [None, ("heron@private.example", "Walrus-9")])
def test_an_app_that_repeats_everything_leaves_nothing_private(tmp_path, login):
    folder = shutil.copytree(PICKY, tmp_path / "giraffe-home")
    values = tmp_path / "pelican.env"
    values.write_text("MOTTO=Flamingo-77\n")
    options = Options(login=login, env_file=values, output=tmp_path / "giraffe-reports")
    with pytest.raises(SandboxError, match="could not get in"):
        run_app(folder / "docker-compose.yml", FakePerson(interactive=False), options)
    file = tmp_path / "giraffe-reports" / "unlatched-help.md"
    assert file.stat().st_mode & 0o777 == 0o600
    text = file.read_text()
    print(text)
    for secret in [*SECRETS, "private.example", str(tmp_path), "unlatched-0", "unlatched-1"]:
        assert secret not in text.lower()
    assert not re.search(r"unlatched-[0-9a-f]{12}", text, re.IGNORECASE)
    assert "python:3-alpine, sha256:" in text
    # The reason is still there, and so are the form and the button.
    assert ("Wrong password" if login else "Password needs a symbol") in text
    assert 'password "Password for <MOTTO>"' in text
    assert "(our password)" in text or "(the password of the account)" in text
    assert "Stopped at " in text
    assert len(text.splitlines()) <= MAX_LINES
