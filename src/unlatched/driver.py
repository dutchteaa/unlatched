"""Lets a coding agent use the app, in the same container as browser.py. Only for agent mode.

browser.py guesses how to get in, and here the agent decides that, with one action at a time.
Everything that the verdict depends on, such as if someone is really in, is still up to browser.py.
Whatever the agent does wrong is in `problem`, and the browser goes on.
"""

import json
import re
import time
from contextlib import suppress
from urllib.parse import unquote, urljoin

from unlatched.browser import (
    CONTROLS,
    FIELDS,
    LOG_OUT,
    PASSWORD_WORD,
    READ_CONTROLS,
    READ_FIELDS,
    UNCLEAR,
    Visitor,
    why_failed,
)
from unlatched.browser import main as run_browser

MAX_SNAPSHOT = 8000  # characters, because an agent has to read all of it after every action
MAX_LINE = 1000  # characters in the address or the title, which can be endless too
REF = re.compile(r"(f\d+)?e\d+")
KEYS = (
    *("Enter", "Escape", "Tab", "Space", "Backspace"),
    *("ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"),
)
# The button or link that a click on this element presses. It can also be around a web component.
PRESSED = f"""(e, hosts) => {{
  let at = e;
  while (at && !at.matches({json.dumps(CONTROLS)}))
    at = at.assignedSlot || at.parentElement || at.getRootNode().host;
  return ({READ_CONTROLS})([at || e], hosts)[0];
}}"""
# The field that gets the text. Playwright also finds it with the label around it.
FILLED = f"""(e, hosts) => {{
  const field = e.matches({json.dumps(FIELDS)}) ? e : e.closest('label')?.control;
  return ({READ_FIELDS})([field || e], hosts)[0];
}}"""

BAD_REF = "a ref looks like e12, and comes from the page"
GONE = "this ref is not on the page anymore. Use one from the page as it is now"
NOT_THE_APP = "this address is not in the app, so we don't open it"
NOT_YET = "don't log out yet, because that ends the tests of this account"
MAYBE_OUT = (
    "the page sent a request that looks like logging out. If you are out now, log in again with the"
    " same account"
)
NOT_BY_ITSELF = (
    "this visitor only opens the start page and the pages where the first account got in. Click on"
    " what the app shows"
)
WELL_KNOWN = "don't make an account with a well-known password, because we test for those later"
NOT_OURS = "use the password of this visitor. Another one can let you in as someone who is not new"
NO_FILE = (
    "the page asked for a file, but we chose none: the app refused ours here before, or choosing it"
    " failed"
)
DID_NOT_OPEN = "this page did not open"
STUCK = "this page doesn't answer anymore, so we closed it. Open another one"


class Refused(Exception):
    """Something that the agent can't do here. The text says why."""


def part_of(snapshot: str, start: int) -> tuple[str, int]:
    """Return the lines from `start` that fit in one answer, and how many come after those."""
    lines, size, shown = snapshot.split("\n")[start:], 0, []
    for line in lines:
        line = line[:MAX_SNAPSHOT]  # one that never fits would stop the agent here
        size += len(line) + 1
        if size > MAX_SNAPSHOT + 1:  # there is no new line after the last one
            break
        shown.append(line)
    return "\n".join(shown), len(lines) - len(shown)


def short(error: Exception, text: str = "") -> str:
    """Return what went wrong, without the log below it. That repeats what we filled in: `text`."""
    why = str(error).partition("\n")[0]
    return (why.replace(text, "...") if text else why)[:300]


class Driver:
    """Gives the agent the page of one visitor at a time."""

    def __init__(self, owner: Visitor):
        self.owner = owner  # account 1
        self.now = owner  # the one whose page the agent uses
        owner.noting = False  # the agent sees what happens, and nobody reads those steps
        self.used = False  # True: account 1 is in, and we looked around in the app
        self.ways_in: set[str] = set()  # the pages where account 1 did something to get in
        self.may_log_out = False

    def commands(self) -> dict:
        return {
            "look": self.look,
            "act": self.act,
            "inside": self.inside,
            "use": self.use,
            "someone else": self.someone_else,
            "someone else done": self.someone_else_done,
            "back": self.back,
            "left": self.left,
            "uploads": self.uploads,
        }

    # --- The page -----------------------------------------------------------

    def look(self, start: int = 0, problem: str = "") -> dict:
        page, title, snapshot = self.now.page, "", ""
        for again in (True, False):
            try:
                snapshot = page.aria_snapshot(mode="ai")
                title = page.title()  # not before the snapshot, because this one waits forever
                break
            except Exception:
                if page.is_closed():
                    raise  # this browser is broken, and not only the page
                if again:
                    self.now.settle()  # it can be on its way to another page
                else:
                    problem = STUCK
        where = {"page": self.now.here()[:MAX_LINE], "title": title[:MAX_LINE]}
        if problem == STUCK:  # in the same tab, no other page would open anymore
            self.now.page = self.now.context.new_page()
        text, left = part_of(snapshot, start)
        return {"ok": True, **where, "snapshot": text, "problem": problem, "left": left}

    def act(self, action: str, ref: str = "", text: str = "") -> dict:
        visitor, problem = self.now, ""
        if action != "goto" and self.is_getting_in():
            # Not where account 1 ends up after that, because that page can be private.
            self.ways_in |= {visitor.here(), visitor.here().partition("?")[0]}
        if not self.may_log_out:
            visitor.asked_out = False
        visitor.files_on, visitor.picked = visitor.page.url, None
        try:
            if action == "goto":
                self.goto(text)
            elif action == "click":
                self.click(self.find(ref))
            elif action == "fill":
                self.fill(self.find(ref), text)
            elif action == "select":
                self.find(ref).select_option(text)
                visitor.settle()
            elif action == "press":
                self.press(ref, text)
            else:
                raise Refused("the actions are goto, click, fill, select and press")
        except Refused as why:
            problem = str(why)
        except Exception as error:
            problem = short(error, text if action in ("fill", "select", "goto") else "")
        if visitor.asked_out and not self.may_log_out:
            problem = MAYBE_OUT
        answer = self.look(problem=problem)
        if visitor.picked is False:
            answer["problem"] = answer["problem"] or NO_FILE
        return {**answer, "file": bool(visitor.picked)}

    def is_getting_in(self) -> bool:
        return self.now is self.owner and not self.used

    def find(self, ref: str):
        if not REF.fullmatch(ref):
            raise Refused(BAD_REF)
        control = self.now.page.locator(f"aria-ref={ref}")
        with suppress(Exception):  # the whole frame can be gone too
            if control.count():  # without this, the action would first wait for it
                return control
        raise Refused(GONE)

    def goto(self, text: str):
        visitor = self.now
        # A browser reads a backslash as a slash, and Python doesn't. Then we would look at another
        # host than the one that it opens.
        address = urljoin(visitor.base, text.replace("\\", "/"))
        # Our proxy answers there itself, and that is no page of the app.
        if not visitor.is_ours(address) or "__unlatched__" in unquote(address):
            raise Refused(NOT_THE_APP)
        if visitor is not self.owner:
            # An address that only account 1 knows would make a leak look as if the app shares it.
            known = {urljoin(visitor.base, place).rstrip("/") for place in ("/", *self.ways_in)}
            if address.rstrip("/") not in known:
                raise Refused(NOT_BY_ITSELF)
        self.keep_in("", address)
        self.open(address)

    def open(self, address: str):
        if not self.now.open(address):
            raise Refused(DID_NOT_OPEN)
        if self.now.is_down():
            raise Refused(f"the app answered with an error: {self.now.status}")

    def keep_in(self, words: str, address: str):
        """Don't log out in the middle of the checks."""
        path = unquote(address.partition("//")[2].partition("/")[2])
        if LOG_OUT.search(f"{words} {path}") and not self.may_log_out:
            raise Refused(NOT_YET)

    def may_press(self, control):
        info = control.evaluate(PRESSED, list(self.now.https))
        self.keep_in(f"{info['label']} {info['hint']}", info["href"] or "")

    def click(self, control):
        self.may_press(control)
        control.click()  # if this opens a window to choose a file, `choose_files` answers it
        self.now.settle()

    def press(self, ref: str, key: str):
        if key not in KEYS:
            raise Refused(f"the keys are {', '.join(KEYS)}")
        control = self.find(ref) if ref else self.now.page.locator(":focus")
        if key in ("Enter", "Space") and control.count():
            self.may_press(control.first)
        if ref:
            control.focus()
        self.now.page.keyboard.press(key)
        self.now.settle()

    def fill(self, control, text: str):
        visitor = self.now
        info = control.evaluate(FILLED, list(visitor.https))
        # A button to show the password makes it a normal field.
        secret = info["kind"] == "password" or bool(PASSWORD_WORD.search(info["name"]))
        if secret:
            self.fill_password(control, text)
            return
        control.fill(text)
        ours = text in (visitor.user, visitor.email)
        if info["kind"] not in ("text", "email") or not text or text in visitor.names:
            return
        if text in (visitor.canary, visitor.password) or visitor.is_for_code(info):
            return  # a name is not secret for us, so never a code for the setup
        if ours or visitor.password_fields(in_frames=True):
            visitor.names.append(text)

    def fill_password(self, control, text: str):
        visitor = self.now
        if self.is_getting_in() or visitor is not self.owner:
            visitor.look_in_frames()  # the login form can be in one
        new = visitor.asks_new_password() or visitor.is_sign_up()
        if new and text in {password for _, password in visitor.common_logins}:
            raise Refused(WELL_KNOWN)
        if visitor is not self.owner and text != visitor.password:
            raise Refused(NOT_OURS)
        control.fill(text)
        if visitor is self.owner:
            visitor.login_page = visitor.here()
        elif new or not visitor.sign_up_page:  # often you have to log in after that
            visitor.sign_up_page = visitor.here()

    # --- Account 1 ----------------------------------------------------------

    def inside(self) -> dict:
        visitor = self.now
        visitor.app_failed = visitor.unclear = False
        visitor.deadline = time.monotonic() + 60
        return {"ok": True, "inside": visitor.got_in()}

    def use(self, **values) -> dict:
        self.used = True
        owner = self.owner
        # Load every file again from now on, but stay logged in. The agent already opened pages
        # while it got in, and we don't test that part of the recording. So a file that comes from
        # the cache after that is never tested.
        owner.context.new_cdp_session(owner.page).send("Network.clearBrowserCache")
        if owner.kept:  # see `keep_files`
            owner.kept = {}
        return owner.use(**values)

    def uploads(self) -> dict:
        """Count the files of account 1 in the whole run, in the same way as `use`."""
        owner = self.owner
        failed = owner.failed_uploads + owner.uploads - owner.accepted  # refused, or never sent
        counts = {"uploads": owner.accepted, "failed_uploads": failed}
        return {"ok": True, **counts, "dropped_upload": owner.dropped}

    def back(self) -> dict:
        """Become account 1 again, who may log out now."""
        self.close_guest()
        self.may_log_out, self.owner.asked_out, problem = True, False, ""
        try:
            self.open(getattr(self.owner, "start", self.owner.home))
        except Refused as why:
            problem = str(why)
        return self.look(problem=problem)

    def left(self) -> dict:
        """Tell if account 1 is really out. See `leave`, which has the same answers."""
        self.owner.deadline = time.monotonic() + 60
        still_in = self.owner.logged_in()
        if still_in is False:
            return {"ok": True}
        if still_in is None:
            why = "the app gave no normal page after the logout button"
        elif not self.owner.asked_out:
            why = "we could not log out"
        else:
            why = "the app still showed private pages after the logout button"
        return {"ok": False, "why": why}

    # --- Someone else -------------------------------------------------------

    def someone_else(self) -> dict:
        """Become a new visitor, who can try to make an account."""
        self.close_guest()
        guest = self.now = self.owner.someone_else()
        account = {"user": guest.user, "email": guest.email, "password": guest.password}
        problem = ""
        try:
            self.open("/")
        except Refused as why:
            problem = str(why)
        return {**self.look(problem=problem), **account}

    def someone_else_done(self) -> dict:
        """Look around as the second account, but only if this visitor really made one.

        The name and the password are new, so nobody can have had this account before. If that did
        not work, it says nothing about the app: the agent can also have missed something.
        """
        answer = {"ok": True, "sign_up": "", "no_sign_up": "", "sign_up_page": "/"}
        guest = self.now
        if guest is self.owner:
            return {**answer, "no_sign_up": "not tested: nobody tried to make a second account"}
        guest.deadline = time.monotonic() + 60
        try:
            if not {guest.user, guest.email} & {*guest.names}:
                answer["no_sign_up"] = "not tested: nobody signed up with the name that we made up"
            elif guest.let_in(with_password=bool(guest.sign_up_page), new_account=True):
                answer["sign_up"] = "a second visitor could create an account"
                guest.look_around()
            elif guest.app_failed:
                answer["no_sign_up"] = why_failed(guest)
            elif guest.unclear:
                answer["no_sign_up"] = f"not tested: {UNCLEAR} it made a second account"
            else:
                # Not that the app refused it, because we didn't see why.
                answer["no_sign_up"] = (
                    "not tested: the second account did not get in, and maybe the app doesn't"
                    " allow one"
                )
            answer["sign_up_page"] = guest.sign_up_page or "/"
        finally:
            self.close_guest()
        return answer

    def close_guest(self):
        if self.now is not self.owner:
            self.now.context.close()
            self.now = self.owner


def main():
    run_browser(lambda visitor: Driver(visitor).commands())


if __name__ == "__main__":
    main()
