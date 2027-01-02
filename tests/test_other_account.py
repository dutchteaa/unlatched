"""Check 5: can another account open what the first one made?"""

import pytest
from test_replay import CANARY, SECRET, App, check, get

from unlatched.classify import Verdict
from unlatched.record import Exchange
from unlatched.replay import (
    COPY_THIS,
    Replayer,
    check_after_logout,
    check_other_account,
    look_again,
)

ALICE_COOKIE = ("Cookie", "session=s1; theme=dark")
BOB_COOKIE = ("Cookie", "session=s2")


def who(request):
    cookies = request.headers.get("Cookie", "")
    return next((name for name, s in (("alice", "s1"), ("bob", "s2")) if s in cookies), None)


def page(alice, bob, stranger=(401, {}, "log in first")):
    answers = {"alice": alice, "bob": bob, None: stranger}
    return lambda request: answers[who(request)]


@pytest.fixture
def web():
    app = App()
    app.pages = {"/": page("welcome alice", "welcome bob")}
    yield app
    app.server.shutdown()
    app.server.server_close()


def run(web, *paths, bob=(), change=lambda: None, headers=(ALICE_COOKIE,), before=()):
    first = check(web, [get(p, *headers) for p in ("/", *paths)], list(before))
    change()
    web.seen.clear()
    second = [get("/", BOB_COOKIE, started=21), *bob]
    return check_other_account(Replayer(web.url, SECRET, pause=0), first, second, canary=CANARY)


def verdicts(result):
    return {r.path: r.verdict for r in result.results}


def test_a_private_page_that_another_account_can_open_is_confirmed(web):
    web.pages["/notes/7"] = page(f"note {CANARY}", f"note {CANARY}")
    result = run(web, "/notes/7")
    assert verdicts(result) == {"/notes/7": Verdict.CONFIRMED}
    assert result.not_tested is None
    # The page belongs to the first account, and the one who can open it is the second.
    assert result.results[0].account == "account 1"


def test_we_know_if_another_account_got_a_picture(web):
    picture = 200, {"Content-Type": "image/png"}, f"png {CANARY}"
    web.pages["/pictures/7"] = page(picture, picture)
    web.pages["/notes/7"] = page(f"note {CANARY}", f"note {CANARY}")
    result = run(web, "/pictures/7", "/notes/7")
    assert {r.path: r.picture for r in result.results} == {"/pictures/7": True, "/notes/7": False}


def test_we_know_which_other_headers_the_second_account_needs(web):
    def api(request):
        found = page(f"note {CANARY}", f"note {CANARY}")(request)
        return found if request.headers.get("X-Csrf-Token") else (401, {}, "no")

    web.pages |= {"/api/7": api, "/notes/7": page(f"note {CANARY}", f"note {CANARY}")}
    alice, bob = ("X-Csrf-Token", "alice-5"), ("X-Csrf-Token", "bob-5")
    own = get("/api/8", BOB_COOKIE, bob, ("X-Trace", "t7"), started=22)
    headers = ALICE_COOKIE, alice, ("X-Trace", "t6")
    result = run(web, "/api/7", "/notes/7", bob=[own], headers=headers)
    needs = {r.path: r.needs for r in result.results}
    assert needs == {"/api/7": (("X-Csrf-Token", COPY_THIS),), "/notes/7": ()}
    assert not any("alice-5" in str(headers) for headers in web.headers_for("/api/7")[1:])


TOKENS = ("X-Csrf-Token", "alice-5"), ("X-Csrf-Token", "bob-5")


def needs_token(web, *paths, text=f"note {CANARY}"):
    """Make pages that need a header too. Without it, the error repeats the address."""
    web.default = lambda request: (404, {}, f"Cannot GET {request.path}")

    def answer(request):
        token = request.headers.get("X-Csrf-Token")
        return page(text, text)(request) if token else web.default(request)

    web.pages |= dict.fromkeys(paths, answer)


def run_with_token(web, *paths):
    own = get("/other", BOB_COOKIE, TOKENS[1], started=22)
    return run(web, *paths, bob=[own], headers=(ALICE_COOKIE, TOKENS[0]))


@pytest.mark.parametrize("needed", [True, False])
def test_an_error_that_repeats_the_address_is_not_the_page(web, needed):
    # Otherwise the command gives this error, and it looks as if we were wrong.
    path = f"/files/{CANARY}.txt"
    needs_token(web, path)
    if not needed:
        web.pages[path] = page(f"note {CANARY}", f"note {CANARY}")
    [found] = run_with_token(web, path).results
    assert found.verdict == Verdict.CONFIRMED
    assert found.needs == ((("X-Csrf-Token", COPY_THIS),) if needed else ())


def test_a_page_that_changes_every_time_also_gets_the_right_headers(web):
    count = iter(range(1000))
    path = f"/files/{CANARY}.txt"
    needs_token(web, path)
    closed = web.pages[path]

    def answer(request):
        found = closed(request)
        return f"{found} {next(count)}" if isinstance(found, str) else found

    web.pages[path] = answer
    [found] = run_with_token(web, path).results
    assert found.needs == (("X-Csrf-Token", COPY_THIS),)


def test_only_the_address_in_a_command_is_asked_more_often(web):
    # An app that shares things can have many of these pages, and it can count our requests.
    guessed = [f"/notes/{n}" for n in range(15)]
    secret = [f"/share/{n:032x}" for n in range(15)]
    needs_token(web, *guessed, *secret)
    results = run_with_token(web, *guessed, *secret).results
    assert len(results) == 30
    # One with a long code in its address is another finding, with a command of its own.
    assert [r.path for r in results if r.needs] == [guessed[0], secret[0]]
    others = {*guessed, *secret} - {guessed[0], secret[0]}
    assert {len(web.headers_for(path)) for path in others} == {2}  # as account 1, and as 2
    assert all(len(web.headers_for(path)) <= 8 for path in (guessed[0], secret[0]))


@pytest.mark.parametrize("refusal", [(404, {}, "not found"), (403, {}, "no"), "your own page"])
def test_a_private_page_that_stays_private_is_fine(web, refusal):
    web.pages["/notes/7"] = page(f"note {CANARY}", refusal)
    result = run(web, "/notes/7")
    assert result.results == []
    assert result.tested == 1
    assert result.closed == ["/notes/7"]


def test_a_page_that_is_the_same_for_everyone_is_fine(web):
    web.pages["/settings"] = page("dark mode", "dark mode")
    web.pages["/notes/7"] = page(CANARY, (404, {}, ""))
    result = run(web, "/settings", "/notes/7")
    assert result.results == []
    # Our text is not on the settings page, so it could never have been a finding.
    assert result.tested == 1


def test_a_part_of_a_page_is_asked_with_the_same_place_as_the_first_account_had(web):
    # The second account was on another page, and with that address the app gives something else.
    note = page(f"note {CANARY}", f"note {CANARY}")
    here = "Next-Url", "/"
    web.pages["/notes/7"] = lambda r: note(r) if r.headers.get("Next-Url") == "/" else (404, {}, "")
    web.pages["/other"] = page("a", "b")
    first = check(web, [get("/", ALICE_COOKIE), get("/notes/7", ALICE_COOKIE, here)])
    second = [get("/", BOB_COOKIE), get("/other", BOB_COOKIE, ("Next-Url", "/other"))]
    replayer = Replayer(web.url, SECRET, pause=0)
    result = check_other_account(replayer, first, second, canary=CANARY)
    assert verdicts(result) == {"/notes/7": Verdict.CONFIRMED}


def test_an_error_page_with_the_name_from_the_address_is_fine(web):
    path = f"/me/{CANARY}/settings"
    web.pages[path] = page(f"settings of {CANARY}", (404, {}, f"<h1>me / {CANARY}</h1> not found"))
    result = run(web, path)
    assert (result.results, result.closed, result.tested) == ([], [path], 1)


def test_the_page_itself_with_the_status_of_an_error_is_found(web):
    path = f"/me/{CANARY}/settings"
    web.pages[path] = page(f"settings of {CANARY}", (403, {}, f"settings of {CANARY}"))
    assert verdicts(run(web, path)) == {path: Verdict.CONFIRMED}


def test_a_file_that_opens_under_every_name_is_found(web):
    file = page(f"my notes {CANARY}", f"my notes {CANARY}")
    web.default = lambda request: file(request) if "/12/" in request.path else (404, {}, "gone")
    path = f"/files/12/{CANARY}.txt"
    assert verdicts(run(web, path)) == {path: Verdict.CONFIRMED}


def test_the_name_of_the_site_on_a_page_for_every_name_is_fine(web):
    title = f"<title>{CANARY}</title>"
    path = f"/files/12/{CANARY}.txt"
    web.default = page(f"my notes {CANARY}", f"{title} no such page")
    result = run(web, path)
    assert (result.results, result.closed) == ([], [path])


def test_a_page_that_only_repeats_the_address_is_fine(web):
    path = f"/search?q={CANARY}"

    def search(request):
        if who(request) == "alice":
            return f"1 result: {CANARY}"
        return f"nothing for {request.path.partition('=')[2]}" if who(request) else (401, {}, "")

    web.default = search
    assert run(web, path).results == []


def test_a_redirect_that_only_repeats_the_address_is_fine(web):
    path = f"/notes/{CANARY}"  # with another name, the answer is 404
    web.pages[path] = page(f"note {CANARY}", (302, {"Location": f"/login?next={path}"}, ""))
    web.pages["/login"] = "log in"
    result = run(web, path, before=[get("/login", started=1.0)])
    assert result.results == []
    assert result.closed == [path]


def test_an_app_that_shares_on_purpose_is_only_for_review(web):
    web.pages["/notes/7"] = page(f"note {CANARY}", f"note {CANARY}")
    web.pages["/notes/8"] = page(f"copy {CANARY}", f"copy {CANARY}")
    # The second account came across our text by itself, on the list of all notes.
    seen = get("/notes", BOB_COOKIE, started=22, canary_received=True)
    result = run(web, "/notes/7", "/notes/8", bob=[seen])
    assert set(verdicts(result).values()) == {Verdict.REVIEW}
    assert len({r.reason for r in result.results}) == 1


def test_a_page_that_stopped_working_is_skipped(web):
    web.pages["/notes/7"] = page(f"note {CANARY}", f"note {CANARY}")
    gone = lambda: web.pages.update({"/notes/7": page((404, {}, ""), CANARY)})  # noqa: E731
    result = run(web, "/notes/7", change=gone)
    assert result.results == []
    assert "no private page" in result.not_tested


def test_a_page_that_is_open_to_everyone_is_not_reported_twice(web):
    web.pages["/open"] = CANARY
    result = run(web, "/open")
    assert result.results == []
    assert [path for path, _ in web.seen if path == "/open"] == []


# --- Whose session it is ----------------------------------------------------


def test_nothing_of_the_first_account_is_sent_as_the_second(web):
    web.pages["/notes/7"] = page(CANARY, "no")
    login = [
        ALICE_COOKIE,
        ("Authorization", "Bearer alice"),
        ("X-Strange-Login", "alice"),
        ("X-Other-Login", "alice"),
        ("Accept", "text/html"),
    ]
    mine = get("/", BOB_COOKIE, ("Authorization", "Bearer bob"), ("X-Strange-Login", "bob"))
    run(web, "/notes/7", headers=login, bob=[mine])
    [first, second] = web.headers_for("/notes/7")
    assert "s1" in first["cookie"]
    assert second["cookie"] == "session=s2"
    assert second["authorization"] == "Bearer bob"
    assert second["x-strange-login"] == "bob"
    assert "x-other-login" not in second
    assert second["accept"] == "text/html"
    assert "alice" not in str(second)


def test_a_session_that_does_not_work_is_not_a_clean_result(web):
    web.pages["/notes/7"] = page(CANARY, CANARY)
    ended = lambda: web.pages.update({"/": page("welcome alice", (401, {}, "log in first"))})  # noqa: E731
    result = run(web, "/notes/7", change=ended)
    assert "session of the second account" in result.not_tested
    assert result.tested == 0


def test_a_login_page_that_changes_every_time_is_not_a_working_session(web):
    # It answers 200 and has a new token in it on every request.
    count = iter(range(1000, 9999))
    login = lambda request: f'<input name="csrf" value="t{next(count)}"> log in'  # noqa: E731
    web.pages["/notes/7"] = page(CANARY, CANARY)
    web.pages["/"] = lambda r: "welcome alice" if who(r) == "alice" else login(r)
    assert "session of the second account" in run(web, "/notes/7").not_tested


def test_without_our_text_on_a_private_page_nothing_can_be_proven(web):
    web.pages["/me"] = page("alice", "bob")
    assert "no private page" in run(web, "/me").not_tested


def test_only_get_is_sent(web):
    web.pages["/notes/7"] = page(CANARY, "no")
    post = Exchange(started=22, method="POST", path="/notes", status=200)
    run(web, "/notes/7", bob=[post, get("/logout", BOB_COOKIE)])
    assert not {path for path, _ in web.seen} & {"/notes", "/logout"}


def test_sessions_that_are_replaced_with_every_answer_keep_working(web):
    # Some apps do that, and refuse the session from before.
    valid = {"alice": "s1-0", "bob": "s2-0"}

    def rotating(text):
        def page(request):
            cookies = request.headers.get("Cookie", "")
            name = next(
                (n for n, session in valid.items() if f"session={session}" in cookies), None
            )
            if name is None:
                return 401, {}, "log in first"
            prefix, _, number = valid[name].partition("-")
            valid[name] = f"{prefix}-{int(number) + 1}"
            return 200, {"Set-Cookie": f"session={valid[name]}; Path=/"}, f"{text} for {name}"

        return page

    web.pages = {path: rotating(CANARY) for path in ("/", "/notes/7", "/notes/8")}
    first = check(web, [get(p, ("Cookie", "session=s1-0")) for p in web.pages])
    assert not first.session_ended
    second = [get("/", ("Cookie", "session=s2-0"), started=21)]
    replayer = Replayer(web.url, SECRET, pause=0)
    result = check_other_account(replayer, first, second, canary=CANARY)
    assert result.not_tested is None
    # With a session that ended, the second account would see nothing, and all would look fine.
    assert verdicts(result) == dict.fromkeys(web.pages, Verdict.CONFIRMED)
    look_again(replayer, first)
    assert not first.session_ended


# --- The logout check comes after this ---------------------------------------


def test_the_logout_check_knows_that_there_is_a_second_account(web):
    # A page such as "2 members" changes when the second account is made, and not by logging out.
    web.pages["/members"] = page("1 member", "no")
    first = check(web, [get("/members", ALICE_COOKIE)])
    web.pages["/members"] = page("2 members", "no")
    replayer = Replayer(web.url, SECRET, pause=0)
    look_again(replayer, first)
    logout = Exchange(started=31, method="POST", path="/logout", status=302)
    assert check_after_logout(replayer, first, [logout]).still_open == ["/members"]


def test_a_session_that_ends_because_of_the_second_account_is_noticed(web):
    web.pages["/me"] = page("alice", "bob")
    first = check(web, [get("/me", ALICE_COOKIE)])
    assert not first.session_ended
    web.pages["/me"] = page((401, {}, ""), "bob")
    look_again(Replayer(web.url, SECRET, pause=0), first)
    assert first.session_ended


# A database shows a new account no rows, and also not a stranger who has its public key.
@pytest.mark.parametrize("made_up, tested", [((401, {}, "bad token"), 1), ("[]", 0)])
def test_a_token_proves_the_login_if_a_made_up_one_is_refused(web, made_up, tested):
    key = ("apikey", "public-key-that-every-visitor-can-read")

    def rows(request):
        if request.headers.get("apikey") != key[1]:
            return 401, {}, "no API key"
        answers = {None: "[]", "Bearer bob": "[]", "Bearer alice": f"note {CANARY}"}
        return answers.get(request.headers.get("Authorization"), made_up)

    web.pages.update({"/rows": rows, "/start": key[1]})
    result = run(
        web,
        "/rows",
        headers=(key, ("Authorization", "Bearer alice")),
        bob=[get("/rows", key, ("Authorization", "Bearer bob"), started=21)],
        before=[get("/start", started=1)],
    )
    assert (result.tested, result.not_tested is None) == (tested, bool(tested))
