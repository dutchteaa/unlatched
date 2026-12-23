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
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

SITE = Path(__file__).parent
DIST = SITE / "dist"
PICTURES = SITE / "dist-pictures"
PAGES = ["", "docs/", "docs/report/", "docs/options/", "docs/sandbox/", "docs/limits/"]
PAGES += ["docs/questions/", "404.html"]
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
def visit(browser, root: str, path: str, width: int, **options):
    """Open a page, and complain about errors, missing files and anything from another website."""
    context = browser.new_context(viewport={"width": width, "height": 900}, **options)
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
    for path in PAGES[1:]:
        with visit(browser, root, path, width, color_scheme=theme) as page:
            if pictures:
                name = path.strip("/").replace("/", "-")
                page.screenshot(path=PICTURES / f"{name}-{width}-{theme}.png")


def check_clicks(browser, root: str) -> None:
    """Walk from the main page through every page of the docs, and back."""
    with visit(browser, root, "", 1440) as page:
        page.locator("header nav a", has_text="Docs").click()
        page.wait_for_url(root + "docs/")
        for path in PAGES[2:-1]:
            page.locator(f"nav.sidebar a[href$='/{path}']").click()
            page.wait_for_url(root + path)
        page.locator("a.site-title").click()
        page.wait_for_url(root)
        page.locator(".act .button").click()
        page.wait_for_url(root + "docs/")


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
