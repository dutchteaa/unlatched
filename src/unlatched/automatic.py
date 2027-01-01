"""Start the automatic browser and tell it what to do. The browser itself is in browser.py."""

import contextlib
import errno
import hashlib
import io
import ipaddress
import json
import os
import platform
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import httpx

from unlatched import sandbox
from unlatched.addon import browser_value
from unlatched.browser import LONG_WAITS
from unlatched.compose import APP_NETWORK, LABEL, PROXY_PORT, PROXY_SERVICE
from unlatched.replay import PROXY_STOPPED, TIME_IS_UP, TimeLimit
from unlatched.sandbox import SandboxError, run_dir

SCRIPT = Path(__file__).with_name("browser.py")
DRIVER = Path(__file__).with_name("driver.py")
# Version 1.66.1, about 4 GB on disk with the newest Docker.
IMAGE = (
    "mcr.microsoft.com/playwright/python"
    "@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2"
)
# The image has the browsers but not the Python library. We download that ourselves and check it,
# because containers can't always reach the internet, for example with a VPN on the host.
VERSION = "1.66.1"
FILES = "https://files.pythonhosted.org/packages"
PACKAGES = {
    "x86_64": {
        f"{FILES}/0b/55/27d1c79fe0f0b9d4049fa74913ae5f27cf5ffddb71d2416b17f532aed987/"
        "playwright-1.66.1-py3-none-manylinux1_x86_64.whl": (
            "e7914239af3b60589b8f6c19ee6fb04a9d65ee094d1be30e7e839f5e71440aa7"
        ),
        f"{FILES}/66/6a/1594f3869c57c149abdb380492529e04d4c0229b5e4d79572c5bd0aaa673/"
        "greenlet-3.5.6-cp312-cp312-manylinux_2_24_x86_64.manylinux_2_28_x86_64.whl": (
            "975736b002ed080d124cf81a79cb7e05cb26d6b3f5c7a7b651c0fcce70353aa1"
        ),
    },
    "aarch64": {
        f"{FILES}/8d/32/e331728501b29e696e158c7c98b252c552acbd6080dc504da9f8412207a8/"
        "playwright-1.66.1-py3-none-manylinux_2_17_aarch64.manylinux2014_aarch64.whl": (
            "097918a80904f811c6a7c1f192b6e43c08a9dbd1aa9e9a1c47c0e281659ddc46"
        ),
        f"{FILES}/27/89/366d2af5061eeefa5012f510d95a99c8620dcc457609838db4d538820318/"
        "greenlet-3.5.6-cp312-cp312-manylinux_2_24_aarch64.manylinux_2_28_aarch64.whl": (
            "e85880b538e59a59f55117b81f208a6660ad5ac328aad9305f812d9b8bc67a0f"
        ),
    },
}
TIMEOUT = 300 + LONG_WAITS  # seconds for one command, because all long waits can be in the same one
LOOK_AT_PROXY = 5  # seconds. How often we look, while the browser is busy
# A page of the app could break into the browser, and then it can say anything to us.
MAX_SAID = 10 * 1024 * 1024  # characters in the whole run. Normally it is less than 1 MB
# An agent gets a page after every action, and a letter that is not English counts as 6 here.
MORE_FOR_AGENTS = 5
MAX_LOG = 1024 * 1024  # characters in the file with its errors
SIGN_UP_ANSWER = {"sign_up": str, "no_sign_up": str, "sign_up_page": str}
PAGE = {"page": str, "title": str, "snapshot": str, "problem": str, "left": int}
# What must be in the answer to these commands if they worked. Those of driver.py come last.
ANSWERS = {
    "before": {"title": str, "setup": bool},
    "use": {
        **{"pages": int, "made": int, "uploads": int, "failed_uploads": int},
        **{"dropped_upload": bool, "pages_left": bool},
    },
    "visit": {"open": bool, "page": str, "password_page": str},
    "second": SIGN_UP_ANSWER,
    "stranger": {"login": str, "no_login": str, "tried": int, "login_page": str},
    **{"look": PAGE, "act": PAGE, "back": PAGE, "inside": {"inside": bool}},
    "someone else": {**PAGE, "user": str, "email": str, "password": str},
    "someone else done": SIGN_UP_ANSWER,
    "uploads": {"uploads": int, "failed_uploads": int, "dropped_upload": bool},
}
# What can also be in an answer.
LISTS = ("contacted", "asked", "not_loaded", "not_reached", "names")
ALSO = {**dict.fromkeys(LISTS, list), "ok": bool, "changed": str}
TEXTS = (*LISTS, "opened")
MORE = {
    "enter": {"how": str},
    "use": {"opened": list},
    "act": {"file": bool},
    "stranger": SIGN_UP_ANSWER,  # if every login works, a stranger also got an account
}
COMMON_LOGINS = [
    ("admin", "admin"),
    ("admin", "password"),
    ("admin", "changeme"),
    ("admin@example.com", "changeme"),
]
# The names of a database, a mail server and the like. Their logins are never for the app.
NOT_THE_APP = r"DB|DATABASE|MYSQL|MARIADB|POSTGRES|PG|MONGO|REDIS|SMTP|RABBIT|S3|MINIO|LDAP"
OTHER_SERVER = re.compile(rf"(?<![a-z])(?:{NOT_THE_APP}|MAIL)", re.I)
# How such a login looks in a log: `DB_ROOT_PASSWORD=`, `"smtp_password":`, `Mail login: `.
OTHER_LOGIN = re.compile(
    rf"{OTHER_SERVER.pattern}\w{{0,30}}[ -]?(?:pass(?:word)?|pwd|login|email)\b"
    r"[\"']?\s*(?:[:=]|is\b)",
    re.I,
)
# A name in a log. It is not the start of an address, such as `http://` or `localhost:3000`.
NAME = r"[\"'`]?(\w[\w.@-]*+)(?!://|:\d{2,5}\b)"
USER = re.compile(rf"\buser(?:name)?\b\W+(?:is\W+)?{NAME}", re.I)
EMAIL = re.compile(rf"(?<![a-z])(?:email|login)\s*[:=]\s*{NAME}", re.I)
NOT_A_NAME = re.compile(
    r"password|name|with|is|created|initialized|account|login|email|localhost|\d+(\.\d+)+"
    r"|not|none|null|true|false|enabled|disabled",
    re.I,
)
# The password comes after `:` or `=`, or else after "is".
SECRET = r"\s*[\"'`]?([^\s\"'`]{6,})"
PASSWORD = re.compile(rf"password\b.*?[:=]{SECRET}", re.I)
PASSWORD_IS = re.compile(rf"password\b.*?\bis\b{SECRET}", re.I)
PASS = re.compile(rf"(?<![a-z])(?:pass|pwd)\s*[:=]{SECRET}", re.I)
NOT_A_SECRET = re.compile(
    r"\([^)]*\)|<[^>]*>|\[[^\]]*\]|(.)\1{5,}|hidden|redacted|masked|requested|enabled|disabled",
    re.I,
)
PROXY_SETTINGS = [
    name
    for kind in ("HTTP", "HTTPS", "FTP", "ALL", "NO")
    for name in (f"{kind}_PROXY", f"{kind}_PROXY".lower())
]


def packages_dir() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache) / "unlatched" / f"playwright-{VERSION}-{platform.machine()}"


def download_packages(packages: dict[str, str] | None = None) -> Path:
    """Download the library once, and refuse anything that is not exactly what we expect."""
    folder = packages_dir()
    if folder.exists():
        return folder
    packages = packages or PACKAGES.get(platform.machine())
    if not packages:
        raise SandboxError(
            f"The automatic browser does not work on {platform.machine()}. Use --manual."
        )
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as unfinished:
        target = Path(unfinished) / "packages"
        for url, expected in packages.items():
            try:
                content = httpx.get(url, timeout=120).raise_for_status().content
            except httpx.HTTPError as error:
                raise SandboxError(f"Could not download {url}: {error}") from error
            if hashlib.sha256(content).hexdigest() != expected:
                raise SandboxError(f"{url} is not the file we expected, so we don't use it.")
            with zipfile.ZipFile(io.BytesIO(content)) as wheel:
                wheel.extractall(target)
        # Unpacking loses the permission to run this program.
        for program in target.glob("playwright/driver/node"):
            program.chmod(0o755)
        # Rename at the end, so a download that was cut short is never used.
        try:
            target.rename(folder)
        except OSError as error:
            # Another run finished first. That one is complete too, and maybe already in use.
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
    return folder


def logins_from_compose(project: dict) -> list[tuple[str, str]]:
    """Find the first login that many apps let you set in the compose file."""
    logins = []
    for service in project["services"].values():
        users, passwords = [], []
        for key, value in (service.get("environment") or {}).items():
            if not value or re.search(rf"(^|_)({NOT_THE_APP}|MAIL_)", key.upper()):
                continue
            value = str(value).replace("$$", "$")
            if re.search(r"PASS(WORD)?$", key.upper()):
                passwords.append(value)
            elif re.search(r"(USER(_?NAME)?|ADMIN_NAME|EMAIL|LOGIN)$", key.upper()):
                users.append(value)
        logins += [(user, password) for password in passwords for user in users or ["admin"]]
    return logins[:4]


def find_logins(run_id: str, entry: str) -> list[tuple[str, str]]:
    """Look for logins in the logs of the app. `entry` is the service that we open."""
    logins = []
    for container, service in sandbox.app_containers(run_id):
        # People can also test a mail app, or a web page for a database.
        own = OTHER_SERVER.search(service)
        if service == entry or not own:
            log = sandbox.container_log(container, lines=300)
            logins += logins_from_logs(log, own[0] if own else "")
    return list(dict.fromkeys(logins))


def logins_from_logs(logs: str, own: str = "") -> list[tuple[str, str]]:
    """Find the password that some apps make up at the first start, in the log of one container.

    `own` is what this app itself is, if that is something like "mail". Then a "mail password" is
    the one that we need.
    """

    def for_another(text: str) -> bool:
        return any(name.lower() != own.lower() for name in OTHER_SERVER.findall(text))

    sure, others = [], []
    user, latest = "admin", ""
    # The patterns are slow with a very long line.
    lines = [
        OTHER_LOGIN.sub(lambda found: "" if for_another(found[0]) else found[0], line[:1000])
        for line in logs.splitlines()
    ]
    for line, after in zip(lines, [*lines[1:], ""], strict=False):
        if named := _find(USER, line, NOT_A_NAME):
            user = latest = named
        else:
            latest = _find(EMAIL, line, NOT_A_NAME) or latest
        # Without a name so far, it can be on the next line.
        name = latest or _find(USER, after, NOT_A_NAME) or _find(EMAIL, after, NOT_A_NAME) or user
        found = PASSWORD if PASSWORD.search(line) else PASSWORD_IS
        if secret := _find(found, line, NOT_A_SECRET):
            # An email address or the next line can be about something else, so try both names.
            sure += [(name, secret), (user, secret)]
        elif secret := _find(PASS, line, NOT_A_SECRET):
            # "Pass" is used for many things, so here the whole line has to be about the app.
            if not for_another(line.partition(secret)[0]):
                others.append((name, secret))
    return list(dict.fromkeys(sure[-8:] + others[-4:]))


def _find(pattern: re.Pattern, line: str, wrong: re.Pattern) -> str:
    found = pattern.search(line)
    return found[1] if found and not wrong.fullmatch(found[1]) else ""


@dataclass(frozen=True)
class SetupCode:
    """A code that the app wants to see in its setup, to know that you can look inside it."""

    code: str = ""  # empty: we know of none
    container: str = ""
    path: str = ""


def find_setup_code(run_id: str) -> SetupCode:
    """Look for a file with a code for the setup. The log of the app has to name it."""
    for container, _ in sandbox.app_containers(run_id):
        for path in code_files_from_logs(sandbox.container_log(container, lines=2000)):
            code = sandbox.read_secret(run_id, container, path)
            # Anything else than one word is another kind of file.
            if code and re.fullmatch(r"[!-~]{6,200}", code):
                return SetupCode(code, container, path)
    return SetupCode()


def code_files_from_logs(logs: str) -> list[str]:
    """Return the files that can hold a code for the setup, according to this log.

    Apps have other secrets in files too, such as the key for their sessions. So the text also has
    to be about a setup or a first start. A path that doesn't exist does no harm.
    """
    setup = (
        r"set[ _-]?up|install|\bfirst\b|\binitial\b|bootstrap|activat|claim|unlock|one[ _-]?time"
    )
    # What is left of a color, such as `[0m`, can stand right before the path.
    lines = re.sub(r"\[[\d;]*m", "", logs).splitlines()
    # Often it is one line, but the path can also be on the next one.
    pairs = [f"{line} {after}" for line, after in zip(lines, lines[1:], strict=False)]
    paths = []
    for text in lines + pairs:
        if re.search(r"secret|token|code", text, re.I) and re.search(setup, text, re.I):
            # Not a part of a link, or of a path that doesn't start at the top.
            paths += re.findall(r"(?<![\w./~])(?:/[\w.@+-]+)+", text, re.ASCII)
    return list(dict.fromkeys(path.rstrip(".") for path in paths))[:10]


@dataclass(frozen=True)
class StrangerCheck:
    """How far someone without an account gets, once the app has its first account."""

    login: str = ""  # a well-known login that works, such as "admin / admin"
    login_page: str = "/"
    tried: int = 0  # how many well-known logins
    no_login: str = ""  # why none was tried
    sign_up: str = ""  # how a stranger got an account
    sign_up_page: str = "/"
    no_sign_up: str = ""  # why a stranger didn't get one


def is_answer(command: str, answer) -> bool:
    """Tell if this is something that `browser.py` can answer to this command."""
    if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
        return False
    if not answer["ok"]:
        needed = {"why": str}
        known = {**ALSO, **needed, **dict.fromkeys(("other_port", "broken", "no_login"), bool)}
    else:
        needed = ANSWERS.get(command, {})
        more = MORE.get(command, {})
        known = {**ALSO, **needed, **more}
        if needed and not answer.keys() <= known.keys():
            return False
    return (
        needed.keys() <= answer.keys()
        and all(type(value) is known.get(name, type(value)) for name, value in answer.items())
        and all(isinstance(text, str) for name in TEXTS for text in answer.get(name, []))
    )


# What `note()` in browser.py can say, and what is in each row of its lists.
STEP = {
    **dict.fromkeys(("at", "tries", "opened", "error", "blocked", "pressed"), str),
    **dict.fromkeys(("filled", "fields", "sent", "says"), list),
    "status": int,
    "failed": bool,
    "silent": bool,
}
ROWS = {"filled": [str, str, str], "fields": [str, str], "sent": [str, int]}


def is_step(step) -> bool:
    """Tell if everything in this step is something that `browser.py` can say."""
    return (
        isinstance(step, dict)
        and all(type(value) is STEP.get(name) for name, value in step.items())
        and all(isinstance(text, str) for text in step.get("says", []))
        and all(
            isinstance(row, list) and [type(value) for value in row] == kinds
            for name, kinds in ROWS.items()
            for row in step.get(name, [])
        )
    )


def read_line(line: str):
    """Read what the browser said, without half of a character that takes two places.

    That is possible in a page, but not in a file or on a screen.
    """
    return json.loads(json.dumps(json.loads(line), ensure_ascii=False).encode(errors="replace"))


def proxy_address(run_id: str) -> str:
    """Return the address of our proxy. Another container could have the same name."""
    ours = ("--filter", f"label={LABEL}={run_id}")
    service = ("--filter", f"label=com.docker.compose.service={PROXY_SERVICE}")
    network = f'(index .NetworkSettings.Networks "unlatched-{run_id}_{APP_NETWORK}")'
    try:
        [container] = sandbox.docker("ps", "--quiet", *ours, *service).split()
        address = sandbox.docker("inspect", "--format", f"{{{{{network}.IPAddress}}}}", container)
        return str(ipaddress.IPv4Address(address))
    except ValueError:
        raise SandboxError("Can't find the proxy of the sandbox.") from None


class AutomaticBrowser:
    """The browser container. Use it with `with`, and give it one command at a time."""

    driven = False

    def __init__(
        self,
        run_id: str,
        port: int,
        canary: str,
        *,
        own: str | None = None,
        places: Iterable[str] = (),
        container_ports: dict[int, int] | None = None,
        login: tuple[str, str] | None = None,
        compose_logins: list[tuple[str, str]] | None = None,
        limit: TimeLimit | None = None,
        driven: bool = False,  # True: a coding agent uses the app, with the commands of driver.py
    ):
        self.limit = limit or TimeLimit()
        self.driven = driven
        self.run_id = run_id
        self.name = f"unlatched-{run_id}-browser"
        dns = sandbox.dns_address(run_id)
        self.config = {
            # This container has a localhost of its own, so there an app can have the address
            # that it needs. On this machine, the live app can be on that port.
            "address": own or f"127.0.0.1:{port}",
            "places": list(places),  # all other addresses on localhost that lead to the app
            "container_ports": container_ports or {},  # to name the right one if it can't get in
            "proxy": proxy_address(run_id),
            "proxy_port": PROXY_PORT,
            "network": str(dns.network),
            "canary": canary,
            "not_recorded": browser_value(sandbox.secret(run_id)),
            "password": f"Unlatched-{secrets.token_hex(6)}-7",
            "given_logins": [login] if login else compose_logins or [],
            "only_given": login is not None,
            "common_logins": COMMON_LOGINS,
        }
        packages = download_packages()
        scripts = {SCRIPT: "/unlatched/browser.py"}
        path, program = "/unlatched/packages", ("/unlatched/browser.py",)
        if driven:  # in a folder with our name, so driver.py can import browser.py in the usual way
            scripts = {file: f"/unlatched/unlatched/{file.name}" for file in (SCRIPT, DRIVER)}
            path, program = f"{path}:/unlatched", ("-m", "unlatched.driver")
        self.command = [
            *("docker", "run", "--rm", "--interactive", "--name", self.name),
            *("--label", f"{LABEL}={run_id}"),
            # Only the app's network: pages in this browser can't reach the internet or the host.
            *("--network", f"unlatched-{run_id}_{APP_NETWORK}"),
            # Docker doesn't pass on questions from that network, but don't depend on that alone.
            *("--dns", str(dns.ip), "--dns-search", "."),
            *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
            *("--memory", "2g", "--shm-size", "512m", "--pull", "never"),
            *("--pids-limit", "4096"),  # programs and threads together
            *("--oom-score-adj", "1000"),  # see `add_limits`
            *("--log-driver", "none"),  # we read what it says ourselves, and only a part of it
            *("--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp"),
            *("--env", f"PYTHONPATH={path}"),
            # Docker gives the proxy from the user's settings to every container that it starts.
            *(part for name in PROXY_SETTINGS for part in ("--env", f"{name}=")),
            *(part for file, to in scripts.items() for part in ("--volume", f"{file}:{to}:ro")),
            *("--volume", f"{packages}:/unlatched/packages:ro"),
            *(IMAGE, "python3", *program),
        ]
        # The user may need these, when they have to go on by hand.
        self.user = "unlatched or unlatched@example.com"
        self.password = self.config["password"]
        self.names: list[str] = []  # what our account is called in the app
        self.log = run_dir(run_id) / "browser.log"
        self.answers: queue.Queue = queue.Queue()
        self.steps: list[dict] = []  # what the browser did to get in, for the help file
        self.contacted: set[str] = set()  # other servers that the pages load something from
        self.asked: set[str] = set()  # the ones in `places` that the pages asked for
        self.not_loaded: set[str] = set()  # what the pages asked for with https:// on our address
        self.not_reached: set[str] = set()  # what they asked straight from a container
        self.broken = ""  # why this browser is gone

    def __enter__(self):
        self.process = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        threading.Thread(target=self._read, daemon=True).start()
        self.log_saver = threading.Thread(target=self._save_log, daemon=True)
        self.log_saver.start()
        started = self._send(self.config, timeout=60)
        if not started["ok"]:
            raise SandboxError(f"The automatic browser did not start: {started['why']}")
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        """Stop the browser. Closing it twice is fine."""
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()  # cleanup removes the container

    def remove(self) -> None:
        """Stop the browser right now, also in the middle of a command."""
        with contextlib.suppress(SandboxError):
            sandbox.docker("rm", "--force", "--volumes", self.name)
        self.close()

    def do(self, command: str, timeout: float = TIMEOUT, **values) -> dict:
        """Run one command. The answer always has `ok`, and `why` if it did not work.

        It has `broken` if that is our own problem, and not something that the app doesn't have.
        """
        if command == "start over":
            self.steps.clear()
        answer = self._send({"do": command, **values}, timeout)
        if not is_answer(command, answer):
            answer = self._stopped()
        self.contacted.update(answer.pop("contacted", []))
        self.asked.update(answer.pop("asked", []))
        self.not_loaded.update(answer.pop("not_loaded", []))
        self.not_reached.update(answer.pop("not_reached", []))
        # The app wanted a new password for this account, so it now has ours.
        self.user = answer.pop("changed", self.user)
        self.names = answer.pop("names", self.names)
        return answer

    def _send(self, message: dict, timeout: float) -> dict:
        if self.broken:
            return {"ok": False, "why": self.broken, "broken": True}
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
            line = self._answer(min(timeout, self.limit.left))
        except queue.Empty:
            # A late answer would look like the one to the next command. And this browser would
            # still use the app, while we think that it is someone else.
            if not self.limit.left:
                self.limit.stop(TIME_IS_UP)
            self.remove()
            return self._gone("the automatic browser stopped, because it took too long")
        except (OSError, ValueError):  # it is gone, or we stopped it ourselves
            line = ""
        try:
            answer = read_line(line)
        except (ValueError, RecursionError):  # also without a line
            answer = None
        return answer if is_answer("", answer) else self._stopped()

    def _stopped(self) -> dict:
        """Remember that it stopped. After a strange answer it is still there, so remove it."""
        self.remove()
        self.log_saver.join(5)
        details = self.log.read_text()[-500:].strip()
        return self._gone(f"the automatic browser stopped. {details}".strip())

    def _answer(self, timeout: float) -> str:
        """Wait for the next answer. Without our proxy no page loads, so then don't wait."""
        end = time.monotonic() + timeout
        while True:
            left = max(end - time.monotonic(), 0)
            try:
                return self.answers.get(timeout=min(left, LOOK_AT_PROXY))
            except queue.Empty:
                if left <= LOOK_AT_PROXY:
                    raise
                with contextlib.suppress(SandboxError):  # if Docker can't tell, wait
                    if not sandbox.proxy_runs(self.run_id):
                        self.limit.stop(PROXY_STOPPED)
                        raise

    def _gone(self, why: str) -> dict:
        self.broken = self.limit.why(why)
        return {"ok": False, "why": self.broken, "broken": True}

    def _read(self) -> None:
        left = MAX_SAID * (MORE_FOR_AGENTS if self.driven else 1)
        with contextlib.suppress(ValueError, RecursionError):  # this is not from our script
            while line := self.process.stdout.readline(left):
                left -= len(line)
                if line.startswith('{"step":'):
                    step = read_line(line)["step"]
                    if not is_step(step):
                        break
                    self.steps.append(step)
                else:
                    self.answers.put(line)
        self.answers.put("")
        while self.process.stdout.read(65536):  # `docker run` only stops if someone reads the rest
            pass

    def _save_log(self) -> None:
        left = MAX_LOG
        with self.log.open("w") as log:
            while text := self.process.stderr.read(1000):  # all of it, or the browser would wait
                log.write(text[:left])
                left -= len(text[:left])
