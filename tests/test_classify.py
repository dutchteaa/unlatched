"""What an answer means. Every rule is tested from both sides: the leak and the false alarm."""

from dataclasses import replace

import pytest

from unlatched.classify import Answer, Classified, Verdict, classify, is_listing, same_page

CANARY = "unlatched-0a1b2c3d"
RUN_STARTED = 1797980000.0  # Tue, 22 Dec 2026 22:53:20 GMT
BEFORE = "Wed, 02 Dec 2026 18:21:47 GMT"
DURING = "Tue, 22 Dec 2026 23:41:09 GMT"


def answer(body="", status=200, path="/notes", **headers):
    named = [(name.replace("_", "-"), value) for name, value in headers.items()]
    return Answer(path, status, named, body if isinstance(body, bytes) else body.encode())


def verdict(anonymous, control=None, path="/notes", **options):
    defaults = {"public_before": False, "known_pages": [], "echoes": []}
    result = classify(
        control or answer("private", path=path),
        anonymous,
        canary=CANARY,
        started=RUN_STARTED,
        **{**defaults, **options},
    )
    return result.verdict


def login(token, path="/x"):
    return answer(f'<form><input value="{token}"></form><p>Log in to see {path}</p>', path=path)


# --- The rules, in order ----------------------------------------------------


@pytest.mark.parametrize("control", [answer(status=404), answer(status=500), answer(status=401)])
def test_a_failed_control_is_skipped(control):
    assert verdict(answer(CANARY), control) == Verdict.SKIPPED


def test_no_answer_is_skipped():
    no_control = classify(
        None, None, canary=CANARY, started=0, public_before=False, known_pages=[], echoes=[]
    )
    assert no_control.verdict == Verdict.SKIPPED
    assert verdict(None) == Verdict.SKIPPED


def test_too_many_requests_is_skipped():
    assert verdict(answer(status=429)) == Verdict.SKIPPED


@pytest.mark.parametrize(
    "anonymous",
    [
        answer(f"<li>{CANARY}</li>"),
        answer(f"<li>{CANARY.upper()}</li>"),
        answer(b"\x89PNG\x00\xff" + CANARY.encode()),
        answer(f"not allowed: {CANARY}", status=403),
        answer(status=302, Location=f"/media/{CANARY}.txt"),
        answer("x", Content_Disposition=f'attachment; filename="{CANARY}.txt"'),
    ],
    ids=["page", "upper case", "binary", "error page", "redirect", "file name"],
)
def test_the_canary_is_confirmed(anonymous):
    assert verdict(anonymous) == Verdict.CONFIRMED


def test_the_canary_counts_even_if_the_page_was_public_before_or_has_an_old_date():
    leak = answer(CANARY, Last_Modified=BEFORE)
    assert verdict(leak, public_before=True) == Verdict.CONFIRMED


def test_a_page_from_before_login_is_public():
    assert verdict(answer("welcome"), public_before=True) == Verdict.PUBLIC


@pytest.mark.parametrize("status", [401, 403, 404, 410, 301, 302, 303, 307, 308])
def test_a_refusal_or_redirect_is_protected(status):
    assert verdict(answer("private", status=status)) == Verdict.PROTECTED


def test_the_login_page_is_protected_although_it_says_200():
    pages = [login("t1", "/a"), login("t2", "/b")]
    assert verdict(login("t3", "/notes"), known_pages=[pages]) == Verdict.PROTECTED


def test_a_login_page_that_was_also_shown_before_login_is_still_protected():
    # The page itself is private. A visitor only ever got the login page there.
    pages = [login("t1", "/a"), login("t2", "/b")]
    shown = login("t3", "/notes")
    assert verdict(shown, known_pages=[pages], public_before=True) == Verdict.PROTECTED


def test_a_public_page_is_not_compared_with_itself():
    about = answer("about us", path="/about")
    result = verdict(about, path="/about", known_pages=[[about, about]], public_before=True)
    assert result == Verdict.PUBLIC


def test_a_page_like_the_login_page_with_something_extra_is_not_protected():
    pages = [login("t1", "/a"), login("t2", "/b")]
    leak = answer(login("t3").body + b"<p>secret</p>", path="/x")
    assert verdict(leak, known_pages=[pages]) == Verdict.REVIEW


@pytest.mark.parametrize(
    "kind",
    [
        "text/css",
        "text/javascript; charset=utf-8",
        "application/javascript",
        "application/wasm",
        "font/woff2",
    ],
)
def test_code_and_fonts_came_with_the_app(kind):
    assert verdict(answer("x", Content_Type=kind)) == Verdict.SHIPPED


@pytest.mark.parametrize(
    "kind", ["application/octet-stream", "application/zip", "application/wasm-other", ""]
)
def test_another_binary_file_can_be_an_upload(kind):
    # The bytes are those of a WebAssembly file, but only the content type counts.
    assert verdict(answer(b"\0asm\1\0\0\0", Content_Type=kind)) == Verdict.REVIEW


def test_code_with_the_canary_is_still_a_leak():
    leak = answer(b"\0asm\1\0\0\0" + CANARY.encode(), Content_Type="application/wasm")
    assert verdict(leak) == Verdict.CONFIRMED


def test_a_file_from_before_the_run_came_with_the_app():
    assert verdict(answer("x", Content_Type="image/png", Last_Modified=BEFORE)) == Verdict.SHIPPED


@pytest.mark.parametrize(
    "date", [DURING, "Thu, 01 Jan 1970 00:00:00 GMT", "Tue, 01 Jan 1980 00:00:00 GMT", "soon", ""]
)
def test_a_new_missing_or_fake_date_proves_nothing(date):
    file = answer("x", Content_Type="image/png", Last_Modified=date)
    assert verdict(file) == Verdict.REVIEW


COPIED = "Tue, 22 Dec 2026 22:53:50 GMT"  # by the app itself, 30 seconds after the start
OPENED = RUN_STARTED + 60  # when the browser opened the app


def media(kind="image/jpeg", date=COPIED, body="a sample", **options):
    return replace(answer(body, Content_Type=kind, Last_Modified=date), **options)


@pytest.mark.parametrize("kind", ["image/jpeg", "Image/PNG; x=1", "video/mp4", "audio/mpeg"])
def test_media_from_before_anyone_used_the_app_came_with_it(kind):
    assert verdict(media(kind), media(kind), opened=OPENED) == Verdict.SHIPPED


@pytest.mark.parametrize(
    ("anonymous", "control", "opened"),
    [
        # We don't know if uploads are open, so these can show that they are.
        (media(), media(), None),
        # Someone could have made it: us, or a script that we started.
        (media(date=DURING), media(date=DURING), OPENED),
        (media(date="Tue, 22 Dec 2026 22:54:20 GMT"), media(), OPENED),
        (media(date=""), media(), OPENED),
        # A visitor gets something else, or we can't see that.
        (media(), media(body="another"), OPENED),
        (media(cut=True), media(cut=True), OPENED),
        # A page, data or a document can have something private in it on the first day.
        (media("text/html"), media("text/html"), OPENED),
        (media("application/json"), media("application/json"), OPENED),
        (media("application/pdf"), media("application/pdf"), OPENED),
    ],
)
def test_other_files_from_the_start_still_need_review(anonymous, control, opened):
    assert verdict(anonymous, control, opened=opened) == Verdict.REVIEW


def test_our_text_in_a_file_from_the_start_is_still_a_leak():
    ours = media(body=CANARY)
    assert verdict(ours, ours, opened=OPENED) == Verdict.CONFIRMED


def test_the_same_answer_as_with_a_login_needs_review():
    result = classify(
        answer("settings"),
        answer("settings"),
        canary=CANARY,
        started=RUN_STARTED,
        public_before=False,
        known_pages=[],
        echoes=[],
    )
    assert result.verdict == Verdict.REVIEW
    assert "same" in result.reason


@pytest.mark.parametrize("status", [200, 204, 400, 405])
def test_anything_else_needs_review_and_says_why(status):
    result = classify(
        answer("settings"),
        answer("other", status=status),
        canary=CANARY,
        started=RUN_STARTED,
        public_before=False,
        known_pages=[],
        echoes=[],
    )
    assert result.verdict == Verdict.REVIEW
    assert str(status) in result.reason or "different" in result.reason


@pytest.mark.parametrize("status", [500, 502, 503])
@pytest.mark.parametrize("public", [False, True])
def test_an_error_without_a_login_is_not_tested(status, public):
    error = answer("Something went wrong", status=status)
    asked = {"canary": CANARY, "started": RUN_STARTED, "public_before": public}
    # Also if every address gives that error: that does not mean that this one is closed.
    for known in ([], [[replace(error, path="/no-such-page")] * 2]):
        result = classify(answer("settings"), error, known_pages=known, echoes=[], **asked)
        assert result == Classified(Verdict.SKIPPED, "gave an error without a login")
    # Our own text on it is still a leak.
    leak = answer(f"Can't show {CANARY}", status=status)
    result = classify(answer("settings"), leak, known_pages=[], echoes=[], **asked)
    assert result.verdict == Verdict.CONFIRMED
    # And if we can't tell whether it only repeats the address, someone has to look at it.
    if not public:
        result = classify(answer("settings"), leak, known_pages=[], echoes=None, **asked)
        assert result.verdict == Verdict.REVIEW


# --- An address that is repeated --------------------------------------------

FILE = f"/files/{CANARY}.txt"
MADE_UP = ["unlatched-11111111", "unlatched-22222222"]


def echoes(template, **options):
    return [
        answer(
            template.format(name=name),
            path=f"/files/{name}.txt",
            **{k: v.format(name=name) if isinstance(v, str) else v for k, v in options.items()},
        )
        for name in MADE_UP
    ]


@pytest.mark.parametrize(
    ("template", "options"),
    [
        ("Cannot GET /files/{name}.txt", {"status": 404}),
        ("File {name}.txt was not found", {"status": 404}),
        ("", {"status": 302, "Location": "/login?next=%2Ffiles%2F{name}.txt"}),
        ("", {"status": 302, "Location": "/login?next=/files/{name}.txt"}),
    ],
)
def test_a_repeated_address_is_not_a_leak(template, options):
    filled = {k: v.format(name=CANARY) if isinstance(v, str) else v for k, v in options.items()}
    anonymous = answer(template.format(name=CANARY), path=FILE, **filled)
    assert verdict(anonymous, path=FILE, echoes=echoes(template, **options)) == Verdict.PROTECTED


REFUSED = [
    ("no", {"status": 401}),
    ("no", {"status": 403}),
    ("no", {"status": 404}),
    ("", {"status": 302, "Location": "/login"}),
]


@pytest.mark.parametrize(("body", "options"), REFUSED)
def test_a_refusal_with_the_canary_is_not_protected_if_we_could_not_compare(body, options):
    # The answers for the made-up names got lost, so this can be a leak or the address again.
    refused = answer(body, path=FILE, **options)
    found = answer(f"{body} {CANARY}", path=FILE, **options)
    assert verdict(found, path=FILE, echoes=None) == Verdict.SKIPPED
    assert verdict(refused, path=FILE, echoes=None) == Verdict.PROTECTED


def test_a_refusal_that_everyone_gets_for_any_address_is_protected():
    # Here we don't need the made-up names: it is the page for an address that doesn't exist.
    samples = [answer(f"no {n}.txt here", 404, path=f"/files/{n}.txt") for n in ("1a2b", "3c4d")]
    options = {"path": FILE, "echoes": None, "known_pages": [samples]}
    assert verdict(answer(f"no {CANARY}.txt here", 404, FILE), **options) == Verdict.PROTECTED
    assert verdict(answer(f"yes {CANARY}.txt", 404, FILE), **options) == Verdict.SKIPPED


def test_a_leaked_file_is_confirmed_although_its_address_has_the_canary():
    missing = echoes("File {name}.txt was not found", status=404)
    assert verdict(answer(CANARY, path=FILE), path=FILE, echoes=missing) == Verdict.CONFIRMED


def test_a_search_that_finds_the_canary_is_confirmed():
    path = f"/search?q={CANARY}"
    nothing = [answer(f"Results for {n}: none", path=f"/search?q={n}") for n in MADE_UP]
    found = answer(f"Results for {CANARY}: <a>{CANARY}</a>", path=path)
    assert verdict(found, path=path, echoes=nothing) == Verdict.CONFIRMED


# --- The same page ----------------------------------------------------------


def page(text, path="/x"):
    return answer(text, path=path)


def test_only_parts_that_change_every_time_are_ignored():
    samples = [page("<a n='k1'>12:00:01</a>"), page("<a n='k2'>12:00:02</a>")]
    assert same_page(page("<a n='zz'>12:00:59</a>"), samples)
    assert not same_page(page("<b n='k1'>12:00:01</b>"), samples)
    assert not same_page(page("<a n='k1'>12:00:01</a> more"), samples)


def test_a_page_without_changing_parts_must_be_equal():
    samples = [page("hello world"), page("hello world")]
    assert same_page(page("hello world"), samples)
    assert not same_page(page("hello there"), samples)


def test_pages_that_change_shape_never_match():
    # Then we don't know what is normal, so a person has to look.
    samples = [page("a b"), page("a b c d")]
    assert not same_page(page("a b"), samples)


def test_a_different_status_is_a_different_page():
    assert not same_page(answer("x", status=200), [answer("x", status=500)] * 2)


def test_a_word_from_the_address_may_also_be_in_the_menu():
    samples = [
        page("<nav>notes</nav> no /aaaa1", "/aaaa1"),
        page("<nav>notes</nav> no /bbbb2", "/bbbb2"),
    ]
    assert same_page(page("<nav>notes</nav> no /notes", "/notes"), samples)


def test_an_escaped_address_is_recognised():
    samples = [
        page("no /q?a=1&amp;b=x1x1", "/q?a=1&b=x1x1"),
        page("no /q?a=1&amp;b=y2y2", "/q?a=1&b=y2y2"),
    ]
    assert same_page(page("no /z?c=3&amp;d=4", "/z?c=3&d=4"), samples)


# --- Folder listings --------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "<html><head><title>Index of /files/</title></head>",
        "<title>Directory listing for /files/</title>",
        "<h1>Index of /files</h1>",
        '<title>files</title><a href="../">../</a> <a href="a.txt">a.txt</a>',
        '<a href="/">Parent Directory</a> <a href="a.txt">a.txt</a>',
        # What Go makes, now and in older versions. It has no title and no link to the parent.
        '<!doctype html>\n<meta name="viewport" content="width=device-width">\n<pre>\n'
        '<a href="a%20b.txt">a b.txt</a>\n<a href="c/">c/</a>\n</pre>\n',
        '<pre>\n<a href="a.txt">a.txt</a>\n</pre>\n',
    ],
)
def test_folder_listings_are_recognised(text):
    assert is_listing(answer(text))


@pytest.mark.parametrize(
    "text",
    [
        "<title>My files</title>",
        "Our index of prices",
        '<a href="/files/">files</a>',
        "[]",
        "<pre>\n</pre>",
        '<h1>Help</h1><pre>\n<a href="a.txt">a.txt</a>\n</pre>',
        '<pre>\n<a href="a.txt">a.txt</a> is a file\n</pre>',
        '<pre>\n<a href="a.txt">a.txt</a>\n</pre><p>Log in</p>',
    ],
)
def test_normal_pages_are_not_listings(text):
    assert not is_listing(answer(text))


def test_an_error_page_is_not_a_listing():
    assert not is_listing(answer("<title>Index of /files/</title>", status=403))
