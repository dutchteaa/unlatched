"""Check the built site with `uv run python site/check.py`.

Build it first with `site/node.sh npm run build`.

First the links, then the pages in a real browser without internet. Add `--pictures` to save what
the browser saw in site/dist-pictures.
"""

import contextlib
import functools
import http.server
import os
import re
import subprocess
import sys
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

SITE = Path(__file__).parent
DIST = SITE / "dist"
PICTURES = SITE / "dist-pictures"
DOCS = ["docs/", "docs/report/", "docs/options/", "docs/release/", "docs/sandbox/", "docs/limits/"]
DOCS += ["docs/agents/", "docs/questions/", "404.html"]
PAGES = ["", "demo/", *DOCS]
problems = []


def expect(good: bool, problem: str) -> None:
    if not good:
        problems.append(problem)
        print("PROBLEM:", problem, flush=True)


# --- Links -------------------------------------------------------------------


class Page(HTMLParser):
    """Collects the links, the files the page loads, and the places you can link to."""

    def __init__(self, file: Path):
        super().__init__()
        self.links, self.loads, self.ids = [], [], set()
        self.feed(file.read_text())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.ids.add(attrs.get("id"))
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "link" and attrs.get("rel") in ("stylesheet", "icon", "modulepreload", "preload"):
            self.loads.append(attrs["href"])
        if tag == "link" and attrs.get("rel") in ("alternate", "describedby"):
            self.links.append(attrs["href"])
        if tag in ("img", "script", "source", "iframe", "video") and attrs.get("src"):
            self.loads.append(attrs["src"])
        # The picture for shared links needs the whole address.
        if tag == "meta" and attrs.get("property") == "og:image":
            self.links.append(attrs["content"])


def address() -> str:
    config = (SITE / "astro.config.mjs").read_text()
    return re.search(r"new URL\('(.*?)'\)", config)[1].rstrip("/") + "/"


def check_links() -> None:
    root = address()
    pages = {file: Page(file) for file in DIST.rglob("*.html")}
    expect(len(pages) == len(PAGES), f"expected {len(PAGES)} pages, found {len(pages)}")
    for file, page in pages.items():
        name = str(file.relative_to(DIST))
        here = root + name.removesuffix("index.html")
        for link in page.loads:
            expect(urljoin(here, link).startswith((root, "data:")), f"{name} loads {link}")
        for link in page.links + page.loads:
            full = urljoin(here, link)
            if urlsplit(full).netloc != urlsplit(root).netloc:
                continue
            path = unquote(urlsplit(full).path)
            inside = path.startswith(urlsplit(root).path)
            target = DIST / path.removeprefix(urlsplit(root).path)
            target = target / "index.html" if path.endswith("/") else target
            expect(inside and target.is_file(), f"{name} has a broken link: {link}")
            anchor = unquote(urlsplit(full).fragment)
            if anchor and target in pages:
                expect(anchor in pages[target].ids, f"{name} links to a missing part: {link}")


def check_for_agents() -> None:
    """What agents and search engines read has every page of the docs, and leads somewhere."""
    root = address()
    for name in ("llms.txt", "robots.txt"):
        links = re.findall(re.escape(root) + r"[^\s)]*", (DIST / name).read_text())
        expect(bool(links), f"{name} has no links")
        for link in links:
            expect((DIST / link.removeprefix(root)).is_file(), f"{name} has a broken link: {link}")
    for path in DOCS[:-1]:
        markdown = f"{root}{path}index.md"
        expect(markdown in (DIST / "llms.txt").read_text(), f"llms.txt misses {path}")
        expect(markdown in Page(DIST / path / "index.html").links, f"{path} hides its Markdown")


# --- The pages in a browser, inside a container ------------------------------


def serve() -> str:
    """Serve the site with the same path in front of it as on the internet."""
    prefix = urlsplit(address()).path

    class Handler(http.server.SimpleHTTPRequestHandler):
        def translate_path(self, path):
            path = urlsplit(path).path
            if not path.startswith(prefix):
                return "/nowhere"
            return super().translate_path("/" + path.removeprefix(prefix))

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(DIST))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}{prefix}"


@contextlib.contextmanager
def visit(browser, root: str, path: str, width: int, height: int = 900, **options):
    """Open a page, and complain about errors, missing files and anything from another website."""
    context = browser.new_context(viewport={"width": width, "height": height}, **options)
    page = context.new_page()
    name = f"/{path} at {width}"
    page.on("pageerror", lambda error: expect(False, f"{name}: {error}"))
    page.on(
        "request",
        lambda r: expect(r.url.startswith((root, "data:", "blob:")), f"{name} asks for {r.url}"),
    )
    page.on("response", lambda r: expect(r.status < 400, f"{name}: {r.status} for {r.url}"))
    page.goto(root + path, wait_until="networkidle")
    yield page
    too_wide = page.evaluate("document.documentElement.scrollWidth > innerWidth")
    expect(not too_wide, f"{name} is wider than the screen")
    expect(not context.cookies(), f"{name} sets a cookie")
    context.close()


def headlines(page, name: str, width: int) -> None:
    lines = page.evaluate(
        """[...document.querySelectorAll('h1, h2')].map(e => [
             e.textContent,
             Math.round(e.offsetHeight / parseFloat(getComputedStyle(e).lineHeight))
           ])"""
    )
    for text, count in lines:
        most = 3 if width < 500 and text.startswith("See which") else 2
        expect(count <= most, f"{name}: '{text}' takes {count} lines")


def press(page, selector: str, number: int = 0) -> None:
    """Use a control with only the keyboard."""
    control = page.locator(selector).nth(number)
    control.focus()
    outline = control.evaluate("e => getComputedStyle(e).outlineStyle")
    expect(outline != "none", f"you can't see that {selector} has the focus")
    page.keyboard.press("Enter")


def check_home(browser, root: str, width: int, motion: str, pictures: bool) -> None:
    name = f"/ at {width}"
    with visit(browser, root, "", width, reduced_motion=motion) as page:
        latch = page.locator(".switch")
        expect(latch.get_attribute("aria-checked") == "true", f"{name}: does not start logged in")
        page.wait_for_function("document.querySelector('.switch').ariaChecked === 'false'")
        page.wait_for_timeout(1500)
        if pictures:
            page.screenshot(path=PICTURES / f"home-{width}-top.png")
        doors = page.locator(".doors button:visible").count()
        expect(doors == (7 if width > 900 else 4), f"{name}: {doors} doors")
        shown = page.evaluate(
            "[...document.querySelectorAll('.doors button')]"
            ".flatMap((e, i) => e.offsetWidth ? i : [])"
        )
        for number in shown:
            press(page, ".doors button", number)
            path = page.locator(".doors button").nth(number).get_attribute("data-path")
            leaks = page.locator(".doors button").nth(number).get_attribute("data-leaks") == "true"
            said = page.locator(".say").inner_text()
            expect(path in said, f"{name}: door {path} says '{said}'")
            expect(("Open." in said) == leaks, f"{name}: door {path} says '{said}'")
        drawing = "document.querySelector('.switch canvas').toDataURL()"
        lifted = page.evaluate(drawing)
        press(page, ".switch")
        expect(latch.get_attribute("aria-checked") == "true", f"{name}: the latch does not close")
        page.wait_for_timeout(700)
        expect(page.evaluate(drawing) != lifted, f"{name}: the latch does not move")
        press(page, ".switch")
        for number in range(5):
            press(page, ".steps button", number)
            lit = page.locator(".term [data-step]:not(.dim)").count()
            expect(lit > 0, f"{name}: step {number + 1} lights up nothing")
        lines = page.locator(".leak .page").evaluate(
            """e => {
                 const text = document.createRange();
                 text.selectNodeContents(e);
                 return new Set([...text.getClientRects()].map(line => Math.round(line.top))).size;
               }"""
        )
        written = page.locator(".leak .page").text_content().count("\n") + 1
        expect(lines == written, f"{name}: the open answer takes {lines} lines, not {written}")
        press(page, "summary", 4)
        expect(page.locator("details[open]").count() == 2, f"{name}: a finding does not open")
        press(page, "summary", 4)
        slid = page.evaluate(
            "(e => { e.scrollLeft = 99; return e.scrollLeft })(document.querySelector('.shut'))"
        )
        expect(slid == 0, f"{name}: the closed doors can slide away")
        press(page, ".copy")
        page.wait_for_timeout(100)
        expect("the commands" not in page.locator(".copy").inner_text(), f"{name}: copy is silent")
        if width >= 390:
            headlines(page, name, width)
        if pictures:
            press(page, ".steps button", 3)
            for picture in page.locator("img[loading=lazy]").all():
                picture.scroll_into_view_if_needed()
            page.evaluate("document.activeElement.blur(); scrollTo(0, 0)")
            page.wait_for_timeout(300)
            page.screenshot(path=PICTURES / f"home-{width}.png", full_page=True)


def check_bar(browser, root: str, width: int) -> None:
    """The bar stays in view, and never covers the part of the page you jump to."""
    name = f"/ at {width}"
    with visit(browser, root, "", width, reduced_motion="reduce") as page:
        for place in ("0", "1500", "document.body.scrollHeight"):
            page.evaluate(f"scrollTo(0, {place})")
            top = page.evaluate("document.querySelector('header').getBoundingClientRect().top")
            expect(top == 0, f"{name}: the bar is at {top} after scrolling to {place}")
        hidden = page.evaluate(
            """[...document.querySelectorAll('header a')].filter(e => {
                 const { x, y, width, height } = e.getBoundingClientRect();
                 const seen = document.elementFromPoint(x + width / 2, y + height / 2);
                 return width && !e.contains(seen);
               }).length"""
        )
        expect(hidden == 0, f"{name}: {hidden} links in the bar can't be clicked at the bottom")
        page.evaluate("location.hash = 'how'")
        page.wait_for_timeout(200)
        covered = page.evaluate(
            """document.querySelector('header').getBoundingClientRect().bottom
               - document.querySelector('#how h2').getBoundingClientRect().top"""
        )
        expect(covered < 0, f"{name}: the bar covers the heading of 'How it works'")


def check_without_javascript(browser, root: str, pictures: bool) -> None:
    with visit(browser, root, "", 1440, java_script_enabled=False) as page:
        expect(page.locator(".still").is_visible(), "without JavaScript there is no hallway")
        expect(page.locator(".still .light").count() == 3, "without JavaScript the doors are wrong")
        expect(
            not page.locator(".switch").is_visible(), "without JavaScript the latch does nothing"
        )
        expect(page.locator(".steps li").count() == 5, "without JavaScript steps are missing")
        if pictures:
            page.screenshot(path=PICTURES / "home-without-javascript.png")


def in_view(page, selector: str) -> bool:
    """If you can see all of it, below the bar and without scrolling."""
    return page.locator(selector).evaluate(
        """e => {
             const { top, bottom } = e.getBoundingClientRect();
             const bar = document.querySelector('header').getBoundingClientRect().bottom;
             return top >= bar && bottom <= innerHeight;
           }"""
    )


def tab_to(page, selector: str, name: str) -> None:
    """Reach a control with Tab only, and check that its focus outline shows."""
    for _ in range(60):
        if page.evaluate("(s) => document.activeElement === document.querySelector(s)", selector):
            outline = page.evaluate("getComputedStyle(document.activeElement).outlineStyle")
            expect(outline != "none", f"{name}: no focus outline on {selector}")
            return
        page.keyboard.press("Tab")
    expect(False, f"{name}: cannot reach {selector} with Tab")


def first_line_in_view(page) -> bool:
    """If the first line of the new finding is inside the terminal and below the bar."""
    return page.evaluate(
        """() => {
             const term = document.querySelector('.terminal');
             const rects = document.querySelector('.terminal .now').getClientRects();
             if (!rects.length) return false;
             const t = term.getBoundingClientRect(), f = rects[0];
             const bar = document.querySelector('header').getBoundingClientRect().bottom;
             return f.top >= Math.max(t.top, bar) - 1 && f.bottom <= t.bottom + 1;
           }"""
    )


def demo_parts(text: str) -> dict:
    """Cut a run file in the same parts as demo.astro, independently."""
    q_end = text.index("[y/N]: ") + len("[y/N]: ")
    starts = [m.start() for m in re.finditer(r"^(?:CONFIRMED|REVIEW): ", text, re.M)]
    summary = text.index("\n\nOpened by: ", starts[-1]) + 2
    return {
        "command": text[: text.index("\n")],
        "pre": text[:q_end],
        "to_result": text[: starts[0]],
        "findings": [
            text[s : starts[i + 1] if i + 1 < len(starts) else summary]
            for i, s in enumerate(starts)
        ],
    }


def check_demo(browser, root: str, width: int, height: int, pictures: bool) -> None:
    """Go through the whole recorded run with only the keyboard."""
    name = f"/demo/ at {width}x{height}"
    run80 = (SITE / "src/data/run-80.txt").read_text()
    run_text = run80 if width > 900 else (SITE / "src/data/run-40.txt").read_text()
    run_no = (SITE / "src/data/run-no.txt").read_text()
    parts = demo_parts(run_text)
    shown_term = ".terminal"
    guides: list[str] = []

    def term_text(page) -> str:
        return page.locator(shown_term).text_content()

    def guide(page) -> str:
        text = page.locator(".guidebar .guide-say").inner_text().strip()
        expect(bool(text), f"{name}: the guide is empty")
        return text

    def step_ok(page, focused: bool = True) -> None:
        text = guide(page)
        expect(not guides or text != guides[-1], f"{name}: the guide did not change: {text}")
        guides.append(text)
        for sel in (shown_term, ".guidebar", ".run-unit"):
            expect(in_view(page, sel), f"{name}: {sel} is not completely in view")
        geo = page.evaluate(
            """() => {
                 const t = document.querySelector('.terminal').getBoundingClientRect();
                 const g = document.querySelector('.guidebar').getBoundingClientRect();
                 return {tr: t.right, tt: t.top, tb: t.bottom, th: t.height,
                         gl: g.left, gt: g.top, gh: g.height};
               }"""
        )
        if width > 900:
            beside = abs(geo["gl"] - geo["tr"]) <= 1 and abs(geo["gh"] - geo["th"]) <= 2
            expect(beside, f"{name}: guide is not beside and equally high as the terminal")
        else:
            below = abs(geo["gt"] - geo["tb"]) <= 2
            expect(below, f"{name}: guide is not directly below the terminal")
        expect(page.evaluate("scrollY") == 0, f"{name}: the page itself scrolled")
        expect(
            page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
            f"{name}: something is wider than the screen",
        )
        expect(
            page.evaluate(
                "const t = document.querySelector('.terminal'); t.scrollWidth <= t.clientWidth + 1"
            ),
            f"{name}: terminal scrolls sideways",
        )
        if focused:
            expect(
                page.evaluate(
                    "document.querySelector('#demo-unit').contains(document.activeElement)"
                ),
                f"{name}: focus left the demo after a step",
            )

    with visit(browser, root, "demo/", width, height, reduced_motion="no-preference") as page:
        sent = []
        page.on("request", lambda r: sent.append(r.url))
        expect(term_text(page) == parts["command"], f"{name}: wrong start prompt")
        expect(
            page.evaluate("document.activeElement === document.body"),
            f"{name}: demo took focus on load",
        )
        step_ok(page, focused=False)
        if pictures:
            page.screenshot(path=PICTURES / f"demo-{width}-start.png", animations="disabled")

        # Enter right away, with nothing focused, starts the run.
        page.keyboard.press("Enter")
        expect(term_text(page) == parts["pre"], f"{name}: Enter on unfocused body did not start")
        expect(
            page.locator("#yes").is_visible() and page.locator("#no").is_visible(),
            f"{name}: y and n buttons missing",
        )
        step_ok(page)
        if pictures:
            page.screenshot(path=PICTURES / f"demo-{width}-question.png", animations="disabled")

        # y and n only work while focus is inside the demo. Shift+Tab moves to the bar above it.
        for _ in range(30):
            inside = page.evaluate(
                "document.querySelector('#demo-unit').contains(document.activeElement)"
            )
            if not inside:
                break
            page.keyboard.press("Shift+Tab")
        expect(not inside, f"{name}: Shift+Tab never left the demo")
        page.keyboard.press("y")
        page.keyboard.press("n")
        expect(term_text(page) == parts["pre"], f"{name}: y/n worked outside the demo")

        # On the terminal at [y/N], Enter does nothing (the real default is no).
        tab_to(page, shown_term, name)
        page.keyboard.press("Enter")
        expect(term_text(page) == parts["pre"], f"{name}: Enter on terminal answered the question")
        expect(guide(page) == guides[-1], f"{name}: guide changed on Enter at question")

        tab_to(page, shown_term, name)
        page.keyboard.press("n")
        expect(term_text(page) == parts["pre"] + run_no, f"{name}: answering n is wrong")
        expect(page.locator("#again-no").is_visible(), f"{name}: n cannot be run again")
        step_ok(page)
        tab_to(page, "#again-no", name)
        page.keyboard.press("Enter")
        expect(term_text(page) == parts["command"], f"{name}: run again after n failed")
        step_ok(page)

        # Run with the "Run it" button and Enter on the focused "y" button; time the four sentences.
        tab_to(page, "#run", name)
        page.keyboard.press("Enter")
        expect(term_text(page) == parts["pre"], f"{name}: Run it button did not run")
        step_ok(page)
        page.evaluate(
            """() => {
                 const say = document.querySelector('.guide-say');
                 window.__guideLog = [[performance.now(), say.textContent]];
                 new MutationObserver(() => {
                   window.__guideLog.push([performance.now(), say.textContent]);
                 }).observe(say, {childList: true, characterData: true, subtree: true});
               }"""
        )
        expect(page.evaluate("document.activeElement.id") == "yes", f"{name}: y not focused")
        started = time.monotonic()
        page.keyboard.press("Enter")
        expect(page.locator("#skip").is_visible(), f"{name}: no Skip the wait button")
        took_run_pic = False
        while not page.locator("#first").is_visible() and time.monotonic() - started < 13:
            page.wait_for_timeout(150)
            expect(in_view(page, shown_term), f"{name}: terminal left view while running")
            expect(in_view(page, ".guidebar"), f"{name}: guide left view while running")
            if pictures and not took_run_pic and time.monotonic() - started >= 5.5:
                page.screenshot(path=PICTURES / f"demo-{width}-run.png", animations="disabled")
                took_run_pic = True
        elapsed = time.monotonic() - started
        expect(elapsed < 12, f"{name}: run took {elapsed:.2f} seconds (12 or more)")

        log = page.evaluate(
            """() => window.__guideLog.concat(
                 [[performance.now(), document.querySelector('.guide-say').textContent]]
               )"""
        )
        changes = []
        for t, text in log:
            if not changes or changes[-1][1] != text:
                changes.append((t, text))
        phase_guides = [text for _, text in changes[1:-1]]
        expect(
            len(phase_guides) == 4 and len(set(phase_guides)) == 4 and all(phase_guides),
            f"{name}: expected 4 distinct run sentences, got {phase_guides}",
        )
        for i in range(len(phase_guides)):
            seconds = (changes[i + 2][0] - changes[i + 1][0]) / 1000
            expect(seconds >= 2.0, f"{name}: run sentence {i + 1} lasted {seconds:.2f}s (< 2s)")
        result_guide = guide(page)
        expect(
            result_guide.startswith(f"{len(parts['findings'])} things found")
            and "waiting is cut out" in result_guide,
            f"{name}: result guide wrong: {result_guide}",
        )
        expect(term_text(page) == parts["to_result"], f"{name}: text after run is not exact")
        step_ok(page)

        # Every finding one by one, with its first line in view and the main button in its place.
        expect(page.evaluate("document.activeElement.id") == "first", f"{name}: focus not on first")
        main_spot = None
        for k, finding in enumerate(parts["findings"], start=1):
            page.keyboard.press("Enter")
            expect(
                page.locator(".terminal .now").text_content() == finding,
                f"{name}: finding {k} text is not exact",
            )
            expect(first_line_in_view(page), f"{name}: first line of finding {k} is not in view")
            expect(
                page.locator(".count").inner_text() == f"{k} of {len(parts['findings'])}",
                f"{name}: wrong count at finding {k}",
            )
            if width > 900:
                spot = page.evaluate(
                    """() => {
                         const b = document.querySelector('.actions .main:not([hidden])');
                         const r = b.getBoundingClientRect();
                         return [r.left, r.top];
                       }"""
                )
                if main_spot is None:
                    main_spot = spot
                moved = abs(spot[0] - main_spot[0]) > 1 or abs(spot[1] - main_spot[1]) > 1
                expect(not moved, f"{name}: main button moved at finding {k}")
            want = parts["to_result"] + "".join(parts["findings"][:k])
            expect(term_text(page) == want, f"{name}: terminal text wrong at finding {k}")
            step_ok(page)
            if k == 1 and pictures:
                page.screenshot(path=PICTURES / f"demo-{width}-finding.png", animations="disabled")

        page.keyboard.press("Enter")  # "Finish the run", focused after the last finding.
        expect(term_text(page) == run_text, f"{name}: end text is not exactly the run file")
        expect(page.locator("#end-link").is_visible(), f"{name}: no link to the docs at the end")
        step_ok(page)
        if pictures:
            page.screenshot(path=PICTURES / f"demo-{width}-end.png", animations="disabled")

        # "Run it again", then "Skip the wait" and "Show everything".
        tab_to(page, "#again-end", name)
        page.keyboard.press("Enter")
        expect(term_text(page) == parts["command"], f"{name}: Run it again did not reset")
        step_ok(page)

        tab_to(page, "#run", name)
        page.keyboard.press("Enter")
        page.keyboard.press("y")
        page.wait_for_timeout(500)
        tab_to(page, "#skip", name)
        page.keyboard.press("Enter")
        expect(term_text(page) == parts["to_result"], f"{name}: Skip the wait text wrong")
        step_ok(page)

        for k in (1, 2):
            page.keyboard.press("Enter")
            expect(first_line_in_view(page), f"{name}: finding {k} after skip not in view")
            step_ok(page)
        tab_to(page, "#all", name)
        page.keyboard.press("Enter")
        expect(term_text(page) == run_text, f"{name}: Show everything did not show the run")
        step_ok(page)

        expect(not sent, f"{name}: sends something: {sent}")
        expect(
            page.locator(".next a", has_text="See findings like these on one page").count() == 1,
            f"{name}: link to main page findings has wrong text",
        )
        headlines(page, name, width)

    with visit(browser, root, "demo/", width, height, reduced_motion="reduce") as page:
        blink = page.locator(".cursor").evaluate("e => getComputedStyle(e).animationName")
        expect(blink == "none", f"{name}: cursor blinks with reduced motion")
        tab_to(page, "#run", name)
        page.keyboard.press("Enter")
        page.keyboard.press("y")
        expect(page.locator("#first").is_visible(), f"{name}: line by line with reduced motion")
        expect(term_text(page) == parts["to_result"], f"{name}: reduced motion text wrong")
        step_ok(page)
        tab_to(page, "#first", name)
        page.keyboard.press("Enter")
        expect(first_line_in_view(page), f"{name}: reduced motion finding not in view")
        step_ok(page)

    with visit(browser, root, "demo/", width, java_script_enabled=False) as page:
        plain = page.locator(".run-plain")
        expect(plain.is_visible(), f"{name}: without JavaScript there is no full text")
        expect(plain.text_content() == run80, f"{name}: without JavaScript text is not run-80")
        buttons = page.locator(".demo button:visible").count()
        expect(buttons == 0, f"{name}: {buttons} buttons without JavaScript")


def check_copy(browser, root: str) -> None:
    allowed = ["clipboard-read", "clipboard-write"]
    with visit(browser, root, "", 1440, permissions=allowed) as page:
        press(page, ".copy")
        page.wait_for_timeout(100)
        copied = page.evaluate("navigator.clipboard.readText()")
        wanted = "uv tool install unlatched\n"
        expect(
            copied == wanted + "unlatched docker-compose.yml", f"copies the wrong text: {copied}"
        )


def check_docs(browser, root: str, width: int, theme: str, pictures: bool) -> None:
    for path in DOCS:
        with visit(browser, root, path, width, color_scheme=theme) as page:
            if pictures:
                name = path.strip("/").replace("/", "-")
                page.screenshot(path=PICTURES / f"{name}-{width}-{theme}.png")


def check_clicks(browser, root: str) -> None:
    """Walk from the main page through every page of the docs, and back."""
    with visit(browser, root, "", 1440) as page:
        page.locator("header nav a", has_text="Docs").click()
        page.wait_for_url(root + "docs/")
        for path in DOCS[1:-1]:
            page.locator(f"nav.sidebar a[href$='/{path}']").click()
            page.wait_for_url(root + path)
        page.locator("a.site-title").click()
        page.wait_for_url(root)
        page.locator(".act .button", has_text="Test your first app").click()
        page.wait_for_url(root + "docs/")
        page.goto(root)
        page.locator(".act .button", has_text="Try the demo").click()
        page.wait_for_url(root + "demo/")


def share_picture(browser, root: str) -> None:
    """The picture for shared links. Copy it to site/public when the hallway changes."""
    with visit(browser, root, "", 1200, reduced_motion="reduce") as page:
        page.set_viewport_size({"width": 1200, "height": 630})
        page.wait_for_function("document.querySelector('.switch').ariaChecked === 'false'")
        page.add_style_tag(content="nav, .act, .top .lead { display: none !important }")
        page.wait_for_timeout(500)
        page.screenshot(path=PICTURES / "share.png")


def check_search(browser, root: str) -> None:
    with visit(browser, root, "docs/", 1440) as page:
        page.locator("site-search button").first.click()
        page.locator(".pagefind-ui__search-input, dialog input").first.fill("docker.sock")
        page.locator("dialog a", has_text=re.compile("sandbox", re.I)).first.wait_for(timeout=5000)


def in_container(pictures: bool) -> None:
    from playwright.sync_api import sync_playwright

    root = serve()
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
        check_home(browser, root, 1440, "no-preference", pictures)
        check_home(browser, root, 768, "no-preference", pictures)
        check_home(browser, root, 390, "reduce", pictures)
        check_home(browser, root, 320, "reduce", pictures)
        check_bar(browser, root, 1440)
        check_bar(browser, root, 390)
        check_without_javascript(browser, root, pictures)
        # What is left of the screen of a laptop and a phone, below the bars of the browser.
        for width, height in (
            (1440, 780),
            (1366, 650),
            (1024, 700),
            (390, 664),
            (320, 568),
        ):
            check_demo(browser, root, width, height, pictures)
        check_copy(browser, root)
        check_docs(browser, root, 1440, "dark", pictures)
        check_docs(browser, root, 390, "light", pictures)
        check_clicks(browser, root)
        check_search(browser, root)
        if pictures:
            share_picture(browser, root)


def main() -> None:
    from unlatched.automatic import IMAGE, download_packages

    if not DIST.is_dir():
        sys.exit("Build the site first: site/node.sh npm run build")
    check_links()
    check_for_agents()
    PICTURES.mkdir(exist_ok=True)
    command = ["docker", "run", "--rm", "--network", "none"]
    command += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "-e", "PYTHONPATH=/p"]
    command += ["-v", f"{download_packages()}:/p:ro", "-v", f"{SITE.resolve()}:/site:ro"]
    command += ["-v", f"{PICTURES.resolve()}:/site/dist-pictures"]
    command += [IMAGE, "python3", "/site/check.py", "inside", *sys.argv[1:]]
    failed = subprocess.run(command).returncode
    if problems or failed:
        sys.exit("The site has problems.")
    print("No problems found.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["inside"]:
        in_container("--pictures" in sys.argv)
        sys.exit(bool(problems))
    main()
