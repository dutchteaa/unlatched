"""Everything that talks to Docker: read the compose file, check isolation, start, clean up."""

import contextlib
import ipaddress
import json
import os
import platform
import re
import resource
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Container
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import BinaryIO

import httpx

from unlatched.addon import ANSWER_HEADER, OPEN_PATH, REPLAY_HEADER, request_value
from unlatched.compose import (
    COPIES_NAME,
    DNS_SERVICE,
    DROPPED_CAPABILITIES,
    ISOLATED_NETWORK,
    LABEL,
    LOOKUPS_NAME,
    MAX_FILE_SIZE,
    PROXY_IMAGE,
    PROXY_SERVICE,
    RECORDING_NAME,
    BuiltImage,
    Change,
    ComposeError,
    FileCopy,
    add_limits,
    check_files,
    env_file_paths,
    is_an_address,
    use_dns,
)

ADDON = Path(__file__).with_name("addon.py")
LOOKUPS = Path(__file__).with_name("lookups.py")
NETWORK_SETTINGS = Path("/proc/sys/net/ipv4/conf")
MAX_SECRET_SIZE = 1024  # bytes
MAX_LOG_LINE = 2000  # characters
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
READING_MEMORY = 2 * 1024**3  # bytes. `docker` and Compose need less than 0.3 GB each
THREAD_STACK = 2 * 1024**2  # bytes. Also what C takes if there is no limit
ID_TIMEOUT = 10  # seconds. A cleanup may not hang on this, because nobody can stop that
START_TIMEOUT = 15 * 60  # seconds. Large apps can take minutes before every part is ready
CANT_READ = "Compose can't read this file"
HOW_TO_GIVE_VALUES = (
    "Put test values in a file, one NAME=value per line, and pass it with --env-file. "
    "Don't use your real ones."
)
ERROR_WAIT = 45  # seconds. Enough for a slow database to start, without hanging on a broken /
ONLY_A_MESSAGE = (
    "The start page only shows a message. Waiting to see if the app is still starting..."
)
START_PAGE_LIMIT = 16 * 1024  # bytes. Waiting pages are tiny; larger pages are ready at once
START_PAGE_TIMEOUT = 2  # seconds. Stop peeking at a trickling body and treat the app as ready
PULL_HEARTBEAT = 15  # seconds. Without a terminal, `docker pull` is silent during big layers
NO_DOCKER = "Docker is not installed, or not in PATH. Install Docker to run unlatched."
NO_COMPOSE = (
    "Docker Compose is not installed. Install the Docker Compose plugin (`docker compose`)."
)
DOCKER_DENIED = (
    "Can't use Docker: permission denied. Add your account to the `docker` group "
    "(then log out and back in), or check that you have permission to use Docker."
)
DOCKER_UNREACHABLE = (
    "Can't reach Docker. Is Docker running? If it is, check that your account is in the "
    "`docker` group."
)
# The last line is for people who have both. It only counts for that one command.
NEEDS_ENGINE = (
    "unlatched can't check there if the app is isolated, so it did not start the app.\n\n"
    "It needs the normal Docker Engine, on the Linux computer where you start unlatched. A "
    "virtual machine with Linux works too: https://docs.docker.com/engine/install/\n\n"
    "If you already have that here as well, start unlatched like this:\n\n"
    "  DOCKER_HOST= DOCKER_CONTEXT=default unlatched docker-compose.yml"
)
DOCKER_DESKTOP = (
    f"This is Docker Desktop, which runs in a virtual machine of its own. {NEEDS_ENGINE}"
)
DOCKER_ELSEWHERE = (
    "Your `docker` command uses Docker on another computer. That is a setting in DOCKER_HOST or "
    f"`docker context`. {NEEDS_ENGINE}"
)
DOCKER_ROOTLESS = (
    "This is rootless Docker: it runs as a normal user, in a network of its own. " + NEEDS_ENGINE
)
TOO_MUCH_MEMORY = (
    f"Docker Compose needs more than {READING_MEMORY // 1024**3} GB of memory to read this file, "
    "so we stopped it. That happens if the file uses a long text many times, with `&` and `*`."
)
# Runs created in this process that have not yet asked Docker to make any container or network.
_untouched: set[str] = set()


def _compose_missing(stderr: str) -> bool:
    return bool(
        re.search(r"'compose' is not a docker command|unknown command.*compose", stderr, re.I)
    )


def _docker_access_error(stderr: str) -> str | None:
    """Return a clear message if Docker could not be reached or refused permission."""
    low = stderr.lower()
    if "error response from daemon" in low:
        return None
    if "permission denied while trying to connect to" in low:
        return DOCKER_DENIED
    if any(
        phrase in low
        for phrase in (
            "cannot connect to the docker daemon",
            "failed to connect to the docker api",
            "is the docker daemon running",
            "error during connect",
        )
    ):
        return DOCKER_UNREACHABLE
    return None


class SandboxError(Exception):
    """Docker can't do what we need. The message is shown to the user."""


class NoAnswer(SandboxError):
    """The app runs, but nothing ever answered on its port."""


class DownloadError(SandboxError):
    def __init__(self, image: str, hint: str):
        super().__init__(f"Could not download the image {image}.{hint}")
        self.image = image


# --- Running docker ---------------------------------------------------------


def _run(
    args: list[str], *, env: dict | None = None, show: bool = False, timeout: float | None = None
) -> subprocess.CompletedProcess:
    """Run a command. Its own session keeps Ctrl+C from also killing a cleanup command."""
    pipe = None if show else subprocess.PIPE
    try:
        process = subprocess.Popen(
            args,
            env=env,
            stdout=pipe,
            stderr=pipe,
            encoding="utf-8",
            errors="replace",  # app logs can contain anything
            start_new_session=True,
        )
    except FileNotFoundError:
        if args and args[0] == "docker":
            raise SandboxError(NO_DOCKER) from None
        raise
    with process:
        try:
            output, error = process.communicate(timeout=timeout)
        except BaseException as problem:
            # Also what it started itself: `docker compose` is another program than `docker`.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            if isinstance(problem, subprocess.TimeoutExpired):
                name = " ".join(args[:2])
                raise SandboxError(f"`{name}` took too long, so we stopped it.") from None
            raise
    return subprocess.CompletedProcess(args, process.returncode, output, error)


def docker(*args: str) -> str:
    result = _run(["docker", *args])
    if result.returncode:
        stderr = result.stderr.strip()
        if args[:1] == ("compose",) and _compose_missing(stderr):
            raise SandboxError(NO_COMPOSE)
        if problem := _docker_access_error(stderr):
            raise SandboxError(problem)
        raise SandboxError(f"`docker {args[0]}` failed: {stderr}")
    return result.stdout.strip()


@contextlib.contextmanager
def _clean_environment():
    """Yield an environment for `docker compose` without the user's variables and settings."""
    # Compose writes some characters in another way, such as `$` and `&`. Then `parse_compose` can't
    # find this folder in its answer.
    normal = re.fullmatch(r"[\w/.-]+", tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="unlatched-", dir=None if normal else "/tmp") as home:
        # Compose can be installed as a plugin in the user's own Docker folder.
        plugins = Path.home() / ".docker" / "cli-plugins"
        if plugins.is_dir():
            (Path(home) / ".docker").mkdir()
            (Path(home) / ".docker" / "cli-plugins").symlink_to(plugins)
        docker_folder = os.path.dirname(shutil.which("docker") or "/usr/bin/docker")
        yield {
            # Not the one of the user, because a compose file can ask for it with `${PATH}`.
            "PATH": f"{docker_folder}:{SYSTEM_PATH}",
            "HOME": home,
            # Compose can download a part of a compose file. We never want that, and `check_files`
            # refuses it too, because an experimental setting can disappear.
            "COMPOSE_EXPERIMENTAL_GIT_REMOTE": "false",
            "COMPOSE_EXPERIMENTAL_OCI_REMOTE": "false",
        }


@contextlib.contextmanager
def _limited_memory():
    """Limit the memory of this program, and of each program that it starts here.

    With `&` and `*`, a small file can hold the same text thousands of times. This only counts
    memory that a program can really use. Go reserves many times more, for each processor.
    """
    with _limit(resource.RLIMIT_DATA, READING_MEMORY):
        try:
            yield
        except MemoryError:
            raise ComposeError(TOO_MUCH_MEMORY) from None


@contextlib.contextmanager
def _limit(kind: int, most: int):
    before = resource.getrlimit(kind)
    lowest = min(limit for limit in (most, *before) if limit != resource.RLIM_INFINITY)
    resource.setrlimit(kind, (lowest, before[1]))
    try:
        yield
    finally:
        resource.setrlimit(kind, before)


def check_docker() -> None:
    """Stop if this is a kind of Docker where `check_isolation` can never work."""
    result = _run(["docker", "info", "--format", "{{json .}}"])
    if result.returncode:
        return  # the next command says what is wrong
    info = json.loads(result.stdout)
    if info.get("OperatingSystem") == "Docker Desktop":
        raise SandboxError(DOCKER_DESKTOP)
    # This also knows DOCKER_HOST. An address can lead to this computer too, so compare the name.
    where = _run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    by_address = where.returncode == 0 and not where.stdout.startswith("unix:")
    if by_address and info.get("Name") != socket.gethostname():
        raise SandboxError(DOCKER_ELSEWHERE)
    if "name=rootless" in (info.get("SecurityOptions") or []):
        raise SandboxError(DOCKER_ROOTLESS)


def has_image(image: str) -> bool:
    result = _run(["docker", "image", "inspect", image])
    if result.returncode:
        if problem := _docker_access_error(result.stderr):
            raise SandboxError(problem)
        return False
    return True


HOSTS = Path("/etc/hosts")  # the names that this computer knows without asking anyone


def _comes_from_an_address(image: str) -> bool:
    """Tell if Docker would download this image from an address, and not from a website."""
    server, slash, _ = image.partition("/")
    if not slash or not re.search(r"[.:A-Z]|^localhost$", server):
        return False  # then it is from Docker Hub, and the first part is only a name
    name = server.partition(":")[0]
    return server.startswith("[") or is_an_address(name) or _is_local_name(name)


def _own_names() -> set[str]:
    """Return this computer's own hostname, both full and short."""
    name = socket.gethostname().rstrip(".").lower()
    return {name, name.partition(".")[0]} - {""}


def _is_local_name(name: str) -> bool:
    """Tell if this name means this computer or a private address in `/etc/hosts`.

    We don't ask a DNS server. Any other name is in the list of changes, so the user saw it.
    """
    wanted = name.rstrip(".").lower()
    if not wanted:
        return False
    if wanted in _own_names():
        return True
    try:
        lines = HOSTS.read_text(errors="replace").lower().splitlines()
    except OSError:
        return False
    for line in lines:
        address, *names = line.partition("#")[0].split() or [""]
        if wanted in (entry.rstrip(".") for entry in names):
            with contextlib.suppress(ValueError):  # not a real address
                found = ipaddress.ip_address(address)
                found = getattr(found, "ipv4_mapped", None) or found
                if not found.is_global or found.is_multicast:
                    return True
    return False


def _pull(image: str, say: Callable[[str], None]) -> subprocess.CompletedProcess:
    if sys.stdout.isatty():
        return _run(["docker", "pull", image], show=True)
    done = threading.Event()

    def beat() -> None:
        while not done.wait(PULL_HEARTBEAT):
            say("Still downloading...")

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        return _run(["docker", "pull", image], show=True)
    finally:
        done.set()
        thread.join(timeout=1)


def pull_images(images: list[str], tell: Callable[[str], None] | None = None) -> None:
    """Pull with the user's normal Docker login, because `compose up` won't have access to it."""
    say = tell or (lambda _: None)
    for image in dict.fromkeys(images):
        if has_image(image):
            continue
        if image.startswith("sha256:"):
            raise SandboxError(
                f"The local image {image} is gone. Build it again with `docker compose build`."
            )
        if _comes_from_an_address(image):
            raise SandboxError(
                f"The image {image} comes from an address or a local name instead of a public "
                "registry, and that can be anything in your own network. If it is your own "
                f"registry, run `docker pull {shlex.quote(image)}` yourself first."
            )
        say(f"Downloading {image}...")
        if _pull(image, say).returncode:
            hint = (
                ""
                if "@sha256:" in image
                else " If you build it yourself, build it with `docker compose build` first."
            )
            raise DownloadError(image, hint)


def versions() -> str:
    """Return the versions that matter for a problem, on one line."""
    server = docker("version", "--format", "{{.Server.Version}}")
    compose = docker("compose", "version", "--short")
    unlatched = version("unlatched")
    return f"unlatched {unlatched}, Docker {server}, Compose {compose}, {platform.machine()}"


def image_digest(image: str) -> str:
    """Return which version of an image this is. The name stays the same after an update."""
    found = json.loads(docker("image", "inspect", image))[0]
    # An image that was built on this machine only has an id.
    return next((d.partition("@")[2] for d in found.get("RepoDigests") or []), found["Id"])


def was_downloaded(image: str) -> bool:
    """Tell if this image is from a registry. Some versions of Docker can't always tell."""
    found = json.loads(docker("image", "inspect", image))[0]
    # Since Docker keeps images in containerd, one that was built here can have a digest too.
    built_here = (found.get("Identity") or {}).get("Build")
    return bool(found.get("RepoDigests")) and not built_here


# --- Reading the compose file -----------------------------------------------


@dataclass
class Parsed:
    project: dict
    test_env: dict[str, str] = field(default_factory=dict)
    blank_variables: list[str] = field(default_factory=list)
    built: dict[str, BuiltImage] = field(default_factory=dict)
    home: str = ""  # what `~` was for Compose: a folder of ours, that is gone again
    # Images, and the variables in their name that have no value.
    empty_in_image: dict[str, list[str]] = field(default_factory=dict)


def parse_compose(path: Path, env_file: Path | None = None) -> Parsed:
    """Let Compose parse the file, without the user's `.env`, shell variables or `env_file:`s."""
    given = path
    path = Path("/", *path.absolute().parts[1:])  # the first part can be `//`
    if path.is_dir():
        raise ComposeError(
            f"{given} is a folder. Pass the compose file inside it, such as "
            f"{given / 'docker-compose.yml'}."
        )
    try:
        checked = check_files(path)
    except FileNotFoundError:
        raise ComposeError(f"File not found: {given}") from None
    except ComposeError as error:
        if '"<unicode string>"' in str(error):
            raise ComposeError(
                str(error).replace('"<unicode string>"', f'"{given.name}"')
            ) from None
        raise
    except (OSError, UnicodeDecodeError) as error:
        why = getattr(error, "strerror", None) or error
        raise ComposeError(f"Can't read {given}: {why}") from error
    if env_file:
        env_file = env_file.absolute()
        # Without `..`, because `/tests/../app` is not in `/tests`. And the file can be a link.
        folders = {*Path(os.path.normpath(path)).parents, *path.resolve().parents}
        _refuse_real_env_file(env_file, [folder / ".env" for folder in folders])

    check_docker()  # now, so nobody has to answer a question first
    with _clean_environment() as env, _limited_memory():
        # Compose reads copies, below a folder of ours but with the same path. So it can't get
        # anything that we didn't check, and `name:` and `./data` still count from the same folder.
        ours = Path(env["HOME"]) / "checked"
        for file, content in checked.items():
            copy = ours / file.relative_to("/")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(content)

        def config(file: Path, *args: str) -> dict:
            command = ["docker", "compose", "--env-file", str(env_file or "/dev/null")]
            command += ["-f", str(file), "config", "--format", "json", *args]
            # Each thread of `docker` takes a stack as large as `ulimit -s`, and all of it counts as
            # memory. Only do this here, because Python with a small stack crashes on deep JSON.
            with _limit(resource.RLIMIT_STACK, THREAD_STACK):
                result = _run(command, env=env)
            if result.returncode:
                if _compose_missing(result.stderr):
                    raise SandboxError(NO_COMPOSE)
                no_memory = r"(?m)^(SIGSEGV: |(fatal error|runtime.*): .*(memory|pthread))"
                if re.search(no_memory, result.stderr):
                    raise ComposeError(TOO_MUCH_MEMORY)
                error = result.stderr.strip().replace(str(ours), "")
                raise ComposeError(f"{CANT_READ}:\n{error}")
            return json.loads(result.stdout.replace(str(ours), "") or "null") or {}

        test_env = _read_test_values(config, env_file, Path(env["HOME"])) if env_file else {}
        copy = ours / path.relative_to("/")
        variables = config(copy, "--variables")
        unset = {n: v for n, v in variables.items() if n not in test_env and not v["DefaultValue"]}
        missing = sorted(n for n, v in unset.items() if v["Required"])
        if missing:
            raise ComposeError(
                f"This app needs a value for: {', '.join(missing)}. {HOW_TO_GIVE_VALUES}"
            )
        blank = sorted(n for n, v in unset.items() if not v["PresenceValue"])
        try:
            project = config(copy, "--no-env-resolution")
        except ComposeError as error:
            if not blank or not str(error).startswith(CANT_READ):
                raise
            # The file can be fine with the values of the user, and we never read their `.env`.
            raise ComposeError(
                f"These variables have no value: {', '.join(blank)}. {HOW_TO_GIVE_VALUES}\n{error}"
            ) from None

        empty = [n for n, v in variables.items() if not (test_env.get(n) or v["DefaultValue"])]
        empty_in_image = {}
        if empty:
            with contextlib.suppress(ComposeError):  # this is only for a better message
                raw = config(copy, "--no-env-resolution", "--no-interpolate").get("services") or {}
                for name, service in (project.get("services") or {}).items():
                    written = str((raw.get(name) or {}).get("image") or "")
                    names = [n for n in empty if re.search(rf"\$\{{?{re.escape(n)}\b", written)]
                    if names:
                        empty_in_image[str(service.get("image"))] = names

    if not project.get("services"):
        raise ComposeError("There are no services to start in this file.")
    if env_file:
        used = [Path(p) for paths in env_file_paths(project).values() for p in paths]
        _refuse_real_env_file(env_file, used)
    built = _resolve_built_images(project, path)
    return Parsed(project, test_env, blank, built, env["HOME"], empty_in_image)


def _local_image(name: str) -> tuple[str, str] | None:
    """Return (id, date) of a local image, or None if it is not on this machine."""
    result = _run(["docker", "image", "inspect", name])
    if result.returncode:
        error = result.stderr.strip()
        if "no such image" in error.lower():
            return None
        if problem := _docker_access_error(error):
            raise SandboxError(problem)
        raise SandboxError(f"`docker image` failed: {error}")
    found = json.loads(result.stdout)[0]
    image_id = found.get("Id", "")
    if not image_id.startswith("sha256:"):
        return None
    return image_id, (found.get("Created") or "")[:10]


def own_images(project: dict) -> dict[str, BuiltImage]:
    """Return which services use an image that the user built, as far as Docker can tell.

    The maker of a compose file can guess its name, and the user's own settings can be in it.
    """
    found = {}
    for name, service in project["services"].items():
        image = service.get("image") or "-"  # with `provider:`, there is none
        if image.startswith("-") or not has_image(image) or was_downloaded(image):
            continue
        if local := _local_image(image):
            found[name] = BuiltImage(image, local[1])
    return found


def _resolve_built_images(project: dict, path: Path) -> dict[str, BuiltImage]:
    """Replace services without `image:` with the id of the image the user built locally.

    Passing the id (`sha256:...`) instead of `<project>-<service>` keeps Docker from ever
    downloading a stranger's image with the same name from Docker Hub.
    """
    project_name = project.get("name") or path.parent.name
    built = {}
    for name, service in project["services"].items():
        if service.get("image") or not service.get("build"):
            continue
        image = f"{project_name}-{name}"
        found = _local_image(image)
        if found is None:
            where = shlex.join(["-f", str(path), "-p", project_name])
            command = f"docker compose {where} build"
            raise ComposeError(
                f"Service `{name}` is built from source, and the image `{image}` is not on this "
                f"computer. unlatched never builds apps itself. Run `{command}` first, and try "
                "again."
            )
        service["image"], built_date = found
        built[name] = BuiltImage(image, built_date)
    return built


def _refuse_real_env_file(env_file: Path, real: list[Path]) -> None:
    if env_file.resolve() in {p.resolve() for p in real}:
        raise ComposeError(
            f"{env_file} is the file your app normally uses, so it holds your real settings. "
            "Make a separate file with test values."
        )


def _read_test_values(config, env_file: Path, folder: Path) -> dict[str, str]:
    """Let Compose read the file through a made-up service, so quotes work as the user expects."""
    file = folder / "values.json"
    path = str(env_file).replace("$", "$$")
    file.write_text(json.dumps({"services": {"values": {"image": "none", "env_file": [path]}}}))
    values = config(file)["services"]["values"].get("environment") or {}
    # `NAME` without `=` means "take it from the shell".
    return {name: value for name, value in values.items() if value is not None}


# --- One run ----------------------------------------------------------------


def new_run_id() -> str:
    return secrets.token_hex(6)


def new_canary() -> str:
    return f"unlatched-{secrets.token_hex(4)}"


def _check_run_id(run_id: str) -> None:
    # Cleanup deletes whatever matches this, so never let an empty or odd value through.
    if not re.fullmatch(r"[0-9a-f]{12}", run_id):
        raise ValueError(f"not a run id: {run_id!r}")


def _runs_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "unlatched"


def run_dir(run_id: str) -> Path:
    _check_run_id(run_id)
    return _runs_dir() / run_id


def create_run_dir(run_id: str) -> Path:
    path = run_dir(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir(mode=0o700)
    recording_file(run_id).parent.mkdir(mode=0o700)
    lookups_file(run_id).parent.mkdir(mode=0o700)
    with open(path / "secret", "x", opener=lambda *args: os.open(*args, 0o600)) as file:
        file.write(secrets.token_hex(32))
    _untouched.add(run_id)
    return path


def secret(run_id: str) -> str:
    """Return the secret of this run. Only we and our proxy know it, and never the app.

    It proves to us that an answer comes from the proxy, so we never send it with a request.
    """
    return (run_dir(run_id) / "secret").read_text()


def _docker_file(run_id: str) -> Path:
    return run_dir(run_id) / "docker-id"


def recording_file(run_id: str) -> Path:
    return run_dir(run_id) / "recordings" / RECORDING_NAME


def lookups_file(run_id: str) -> Path:
    # In another folder than the recordings, because only the proxy may see those.
    return run_dir(run_id) / "lookups" / LOOKUPS_NAME


# --- Isolation check --------------------------------------------------------


def bridge_name(network_id: str) -> str:
    return f"br-{network_id[:12]}"


def reachable_addresses(addresses: list[dict]) -> list[str]:
    """Return the host addresses on a bridge that a container could use.

    The host always has an fe80:: address there. Containers can't use it: they have no IPv6, and
    we take away the raw sockets that could get around that.
    """
    link_local = ipaddress.ip_network("fe80::/10")
    return [
        a["local"]
        for a in addresses
        if a["family"] != "inet6" or ipaddress.ip_address(a["local"]) not in link_local
    ]


def check_isolation(run_id: str) -> None:
    """Prove on a throwaway network that a container can't reach this machine.

    Older Docker versions accept the `isolated` option and ignore it, so no error means nothing.
    """
    _check_run_id(run_id)
    name = f"unlatched-{run_id}-check"
    label = f"{LABEL}={run_id}"
    options = [f"--opt={k}={v}" for k, v in ISOLATED_NETWORK["driver_opts"].items()]
    # Right before the first thing that we make, because the user can select another Docker.
    _docker_file(run_id).write_text(_docker_id())
    _untouched.discard(run_id)
    try:
        network = docker("network", "create", "--internal", "--label", label, *options, name)
        # Without a container the bridge is down and shows no address at all.
        docker(
            *("run", "--detach", "--label", label, "--name", name, "--network", name),
            *(f"--cap-drop={capability}" for capability in DROPPED_CAPABILITIES),
            *("--oom-score-adj=1000", "--entrypoint", "sleep", PROXY_IMAGE, "60"),
        )
        bridge = bridge_name(network)
        found = reachable_addresses(_host_addresses(bridge))
        filtered = _filters_packets(bridge)
    finally:
        _remove_docker_objects(run_id)
    if found:
        raise SandboxError(
            f"Docker can't fully isolate the app: it could reach this machine at "
            f"{', '.join(found)}. Please update Docker to a recent version from docker.com. "
            "Packages from your Linux distribution can be too old."
        )
    if not filtered:
        raise SandboxError(
            "The app could send packets to services on this machine, because a filter in Linux "
            "is off. Turn it on, and try again:\n\n"
            "  sudo sysctl -w net.ipv4.conf.default.rp_filter=2\n\n"
            "This only changes networks that are made from now on, until you restart this machine."
        )


def _filters_packets(bridge: str) -> bool:
    """Tell if this machine drops what a container sends to it, although it has no address there.

    A program that chooses the network card itself doesn't need a route. Without this filter, its
    packets then arrive on every address of this machine. It never gets an answer, but a DNS server
    here could pass on what it asks. Linux uses the highest of the two settings.
    """
    files = [NETWORK_SETTINGS / name / "rp_filter" for name in ("all", bridge)]
    return any(int(file.read_text()) > 0 for file in files)


def _host_addresses(bridge: str) -> list[dict]:
    try:
        result = _run(["ip", "-json", "address", "show", "dev", bridge])
    except FileNotFoundError:
        raise SandboxError("The `ip` command is missing. Install the iproute2 package.") from None
    if result.returncode:
        raise SandboxError(
            "Docker's network is not on this machine. Docker can be in a virtual machine or on "
            f"another computer. {NEEDS_ENGINE}"
        )
    return [address for link in json.loads(result.stdout) for address in link.get("addr_info", [])]


# --- Starting ---------------------------------------------------------------


def free_port(avoid: Container[int] = ()) -> int:
    """Pick the port before starting, so we can suggest the address as a replacement."""
    while True:
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        if port not in avoid:
            return port


def open_file(path: Path) -> BinaryIO:
    """Open a file where another program can have put something else, and refuse all but a file.

    A link can lead to any other file of the user, and opening a pipe can take forever.
    """
    file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        raise OSError(f"{path} is not a normal file")
    return os.fdopen(file, "rb")


def copy_file(copy: FileCopy) -> None:
    """Copy a file of the user, but only the one that we checked.

    The user answered a question since then. A live app that can write in that folder could have put
    a link in its place, to any other file.
    """
    changed = SandboxError(
        f"{copy.source} changed since we checked it, so we don't use it. Please start again."
    )
    try:
        source = open_file(copy.source)
    except OSError:
        raise changed from None
    with source:
        found = os.fstat(source.fileno())
        same = (found.st_dev, found.st_ino) == copy.identity
        if not same or found.st_size > MAX_FILE_SIZE:
            raise changed
        content = source.read(MAX_FILE_SIZE + 1)  # it can still grow
    if len(content) > MAX_FILE_SIZE:
        raise changed
    copy.target.parent.mkdir(exist_ok=True)
    copy.target.write_bytes(content)
    copy.target.chmod(stat.S_IMODE(found.st_mode) & 0o777)


def start(run_id: str, compose: dict, copies: list[FileCopy]) -> None:
    _is_selected(_saved_docker(run_id), run_id)
    folder = run_dir(run_id)
    for copy in copies:
        copy_file(copy)
    file = folder / "compose.json"
    compose = add_limits(compose, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))

    with _clean_environment() as env:
        # The clean environment also hides which Docker the user has selected.
        env["DOCKER_HOST"] = docker("context", "inspect", "-f", "{{.Endpoints.docker.Host}}")
        command = [
            *("docker", "compose", "--env-file", "/dev/null", "-f", str(file)),
            *("-p", f"unlatched-{run_id}", "up", "--detach", "--pull", "never"),
        ]

        def up(*args: str) -> None:
            result = _run([*command, *args], env=env, timeout=START_TIMEOUT)
            if result.returncode:
                if _compose_missing(result.stderr):
                    raise SandboxError(NO_COMPOSE)
                raise SandboxError(f"The app did not start:\n{result.stderr.strip()}")

        # Docker chooses the address of our DNS server, because a fixed one can be in use on the
        # user's network. So that one starts first, and then the app is told where it is.
        file.write_text(json.dumps(compose, indent=2))
        _untouched.discard(run_id)
        up(DNS_SERVICE)
        compose = use_dns(compose, dns_address(run_id), secret(run_id))
        file.write_text(json.dumps(compose, indent=2))
        up("--no-start")
        _make_volumes_writable(run_id)
        up()


def dns_address(run_id: str, timeout: float = 15) -> ipaddress.IPv4Interface:
    """Wait until our DNS server is ready. Return its address, with the network of the app."""
    deadline = time.monotonic() + timeout
    while not lookups_file(run_id).exists():
        if time.monotonic() > deadline or "exited" in _states(run_id, DNS_SERVICE):
            raise SandboxError("The DNS server of the sandbox did not start.")
        time.sleep(0.05)
    [container] = docker(
        *("ps", "--quiet", "--filter", f"label={LABEL}={run_id}"),
        *("--filter", f"label=com.docker.compose.service={DNS_SERVICE}"),
    ).split()
    form = "{{range .NetworkSettings.Networks}}{{.IPAddress}}/{{.IPPrefixLen}}{{end}}"
    with contextlib.suppress(ValueError):
        address = ipaddress.IPv4Interface(docker("inspect", "--format", form, container))
        if address.network.prefixlen:  # 0 would mean every address in the world
            return address
    raise SandboxError("Can't tell which network Docker gave to the app.")


def _make_volumes_writable(run_id: str) -> None:
    """Let apps that don't run as root write to their empty volumes.

    Docker gives a new volume to root. The user's own folder had the right owner, but we don't use
    that one. This changes only new volumes from this run that belong to root.
    """
    containers = docker("ps", "--all", "--quiet", "--filter", f"label={LABEL}={run_id}").split()
    volumes = []
    for container in json.loads(docker("inspect", *containers)):
        if (container["Config"]["User"] or "root").partition(":")[0] not in ("root", "0"):
            volumes += [m["Name"] for m in container["Mounts"] if m["Type"] == "volume"]
    if not volumes:
        return
    script = 'for d in /v/*; do [ "$(stat -c %u "$d")" != 0 ] || chmod 0777 "$d"; done'
    mounts = [f"--volume={name}:/v/{number}" for number, name in enumerate(volumes)]
    docker(
        *("run", "--rm", "--label", f"{LABEL}={run_id}", "--name", f"unlatched-{run_id}-volumes"),
        *("--network", "none", "--pull", "never", "--oom-score-adj=1000"),
        *("--cap-drop", "ALL", "--user", "0:0", "--entrypoint", "sh", *mounts),
        *(PROXY_IMAGE, "-c", script),
    )


def _peek_html(response: httpx.Response) -> str | None:
    """Read a small HTML start page without hanging on an endless stream."""
    if "html" not in response.headers.get("content-type", "").lower():
        return None
    with contextlib.suppress(ValueError):
        if int(response.headers.get("content-length", 0)) > START_PAGE_LIMIT:
            return None
    encoding = response.headers.get("content-encoding", "").lower()
    if encoding and encoding not in ("identity", "gzip"):
        return None
    chunks, size, limit = [], 0, time.monotonic() + START_PAGE_TIMEOUT
    try:
        for chunk in response.iter_raw():
            chunks.append(chunk)
            size += len(chunk)
            if size > START_PAGE_LIMIT or time.monotonic() > limit:
                return None
    except httpx.TransportError:
        return None
    raw = b"".join(chunks)
    if encoding == "gzip":
        try:
            raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, START_PAGE_LIMIT + 1)
            if len(raw) > START_PAGE_LIMIT:
                return None
        except zlib.error:
            return None
    return raw.decode("utf-8", errors="replace")


def _reloads_itself(value: str) -> bool:
    """Tell if a Refresh value reloads `/` instead of sending the browser somewhere else."""
    if len(value) > 200:  # the app decides what is in it, and this pattern is slow for a long text
        return False
    match = re.fullmatch(
        r"\s*\d+(?:\.\d+)?\s*(?:;\s*(?:url\s*=\s*)?['\"]?([^'\";\s]*)['\"]?)?\s*", value, re.I
    )
    return bool(match and (match[1] or "") in ("", "/", ".", "./"))


def _is_reloading_page(body: str, refresh_header: str = "") -> bool:
    """Tell if this page only reloads itself (Refresh header or meta tag), with no form or link."""
    cleaned = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    if re.search(r"<(?:form|input|a\b[^<>]*\bhref\s*=)", cleaned, re.I):
        return False
    if refresh_header and _reloads_itself(refresh_header):
        return True
    for tag in re.findall(r"<meta\b[^<>]*>", cleaned, re.I):
        if re.search(r"""\bhttp-equiv\s*=\s*(?:"refresh"|'refresh'|refresh\b)""", tag, re.I):
            content = re.search(r"""\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", tag, re.I)
            if content and _reloads_itself(content[1] or content[2] or content[3]):
                return True
    return False


def _has_something_to_do(body: str) -> bool:
    """Tell if a visitor can press, open or fill in something here, or if a script can add that."""
    cleaned = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    tags = r"<(?:a|area|button|embed|form|i?frame|input|object|script|select|summary|textarea)\b"
    refresh = r"<meta\b[^<>]*\bhttp-equiv\s*=\s*[\"']?refresh\b"  # to another page
    return bool(re.search(rf"{tags}|{refresh}|<[^<>]*\son[a-z]+\s*=", cleaned, re.I))


def wait_until_ready(
    run_id: str,
    url: str,
    service: str,
    timeout: float = 120,
    host: str | None = None,
    tell: Callable[[str], None] | None = None,
) -> None:
    """Wait until the app answers through the proxy. Until then the proxy says 502.

    `host` is the address of another part of the app, such as `localhost:8000`.
    """
    say = tell or (lambda _: None)
    deadline = time.monotonic() + timeout
    ours = secret(run_id)
    # The first header keeps our own requests out of the recording.
    headers = {REPLAY_HEADER: request_value(ours), **({"Host": host} if host else {})}
    waiting: dict[str, float] = {}  # why the app is not ready yet, and since when
    told = False
    last_answered = ever_answered = False
    while time.monotonic() < deadline:
        with contextlib.suppress(httpx.TransportError):
            # trust_env=False: never send this through a proxy from the user's settings. And only
            # peek at small HTML pages, because an answer can be endless.
            options = {"timeout": 5, "trust_env": False, "headers": headers}
            with httpx.stream("GET", url, **options) as response:
                # Not earlier: an app that is only too slow for this try is still there.
                last_answered = False
                status, server = response.status_code, response.headers.get("Server", "")
                if response.headers.get(ANSWER_HEADER) == ours:
                    ever_answered = True  # also a 503: then it does listen
                    why = None
                    if status == 500:
                        why = "The app answered with an error (500). "
                        why += "Waiting to see if it is still starting..."
                    elif status == 404 and ONLY_A_MESSAGE in waiting:
                        why = ONLY_A_MESSAGE  # it is still adding its pages
                    elif status == 200 and (body := _peek_html(response)) is not None:
                        refresh = response.headers.get("refresh", "")
                        if _is_reloading_page(body, refresh):
                            why = "The start page keeps reloading itself. "
                            why += "Waiting until the app is ready..."
                        # The start page of another part, such as an API, is for nobody.
                        elif not (host or refresh or _has_something_to_do(body)):
                            why = ONLY_A_MESSAGE
                    if why:
                        last_answered = True
                        if why not in waiting:
                            waiting[why] = time.monotonic()
                            say(why)
                        if time.monotonic() - waiting[why] >= ERROR_WAIT:
                            return
                    elif status not in (502, 503, 504):
                        return
                # The proxy can't put our header on the page that it makes without an answer.
                elif status != 502 or not server.startswith("mitmproxy"):
                    raise SandboxError(
                        "The proxy of the sandbox stopped, and another program has its port now."
                    )
        for name in (service, PROXY_SERVICE):
            states = _states(run_id, name)
            if any(state in ("exited", "dead") for state in states):
                times = f" {again + 1} times" if (again := _restarts(run_id, name)) else ""
                raise SandboxError(f"Service `{name}` stopped{times}, so the app can't be used.")
            if "restarting" in states and not told:
                told = True
                say(
                    f"Service `{name}` stopped, and Docker starts it again. "
                    "Waiting to see if that helps..."
                )
        time.sleep(0.5)
    if last_answered:
        return
    again = _restarts(run_id, service)
    stops = f", and service `{service}` stopped and started again" if again else ""
    error = SandboxError if again or ever_answered else NoAnswer
    raise error(f"The app did not answer within {timeout:.0f} seconds{stops}.")


def stop_restarts(run_id: str, timeout: float = 45) -> bool:
    """From now on, a part that stops stays stopped. Otherwise nobody would know that it did.

    First give parts that are starting again a little more time. Return True if one of them did
    that while we waited.
    """
    names = [name for name, _ in app_containers(run_id)]
    if not names:
        return False
    first = seen = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        now = [(c["RestartCount"], c["State"]["Status"]) for c in _inspect(*names)]
        first = first or now
        if now != seen:
            seen, since = now, time.monotonic()
        # Between two tries it runs for a moment, so look a bit longer.
        steady = time.monotonic() - since >= 3 or not any(count for count, _ in now)
        if steady and "restarting" not in [status for _, status in now]:
            break
        time.sleep(0.5)
    docker("update", "--restart=no", *names)
    if {c["HostConfig"]["RestartPolicy"]["Name"] for c in _inspect(*names)} != {"no"}:
        raise SandboxError("Docker keeps starting the app again if it stops, so we can't test it.")
    return seen != first


def proxy_runs(run_id: str) -> bool:
    """Tell if our own proxy still runs. If not, another program can have its port now."""
    return _states(run_id, PROXY_SERVICE) == ["running"]


def let_people_in(run_id: str, port: int, canary: str = "") -> bool:
    """Let everyone on this computer use the app from now on, and tell if that worked.

    Until then the proxy only answers the automatic browser and us. With `canary`, it looks for that
    text from now on, and no longer for the old one.
    """
    ours = secret(run_id)
    headers = {REPLAY_HEADER: request_value(ours)}
    with contextlib.suppress(httpx.HTTPError):  # the proxy can just have stopped
        url = f"http://127.0.0.1:{port}{OPEN_PATH}" + (f"?{canary}" if canary else "")
        answer = httpx.post(url, headers=headers, timeout=5, trust_env=False)
        return answer.headers.get(ANSWER_HEADER) == ours
    return False


def _states(run_id: str, service: str) -> list[str]:
    return docker(
        *("ps", "--all", "--format", "{{.State}}"),
        *("--filter", f"label={LABEL}={run_id}"),
        *("--filter", f"label=com.docker.compose.service={service}"),
    ).split()


def _inspect(*containers: str) -> list[dict]:
    return json.loads(docker("inspect", *containers)) if containers else []


def _restarts(run_id: str, service: str) -> int:
    """Return how many times Docker started this part again."""
    names = [name for name, s in app_containers(run_id) if s == service]
    return max((container["RestartCount"] for container in _inspect(*names)), default=0)


def _parts(run_id: str) -> list[tuple[str, dict]]:
    """Return what Docker knows about each container of the app, with the name of its service."""
    found = _inspect(*(name for name, _ in app_containers(run_id)))
    return [(c["Config"]["Labels"]["com.docker.compose.service"], c) for c in found]


def _is_down(container: dict) -> bool:
    return container["State"]["Status"] in ("exited", "dead", "restarting")


def refused_services(run_id: str, error: str = "") -> list[str]:
    """List the parts that Docker could not start, such as with a user that doesn't exist.

    If it could not even make the container, only Compose can tell which part it was. Not every
    version does that, so without such a line in the `error` we don't know it.
    """
    line = rf"^ *Container unlatched-{run_id}-(\S+)-\d+ +Error response from daemon"
    started = {service for service, c in _parts(run_id) if c["State"].get("Error")}
    return sorted(started or re.findall(line, error, re.MULTILINE))


def gave_up_on(run_id: str, services: dict) -> list[str]:
    """List the parts that stopped while another one waited until they work.

    Then Compose gives up at the first stop, also if Docker starts that part again. Every version
    says that in another way, so look at what Docker knows. `services` is from the compose file.
    """
    parts = dict(_parts(run_id))
    waits = [
        (needed, config["condition"])
        for service, settings in services.items()
        for needed, config in (settings.get("depends_on") or {}).items()
        if config.get("required", True) and needed in parts
        # This one never started, so something held it back.
        if service in parts and parts[service]["State"]["Status"] == "created"
    ]

    def failed(service):
        return _is_down(parts[service]) and parts[service]["State"]["ExitCode"]

    # Then a part that stopped once, and is starting again, is not the reason.
    if refused_services(run_id) or any(
        condition == "service_completed_successfully" and failed(name) for name, condition in waits
    ):
        return []
    return sorted(
        {
            name
            for name, condition in waits
            if condition == "service_healthy"
            and (_is_down(parts[name]) or parts[name]["RestartCount"])
            and (parts[name]["State"].get("Health") or {}).get("Status") != "healthy"
        }
    )


def crashed_services(run_id: str, main: str = "", *needed: str) -> list[str]:
    """List the parts of the app that stopped with an error.

    Without an error it is normal: some parts only prepare something, such as the database. If the
    app did not start, give the `main` part, that we open, and the ones that are `needed` by
    another part. Those may never stop, not even if Docker started them again.
    """
    crashed = set()
    for service, container in _parts(run_id):
        stopped = _is_down(container)
        if (stopped and container["State"]["ExitCode"] != 0) or (
            service in (main, *needed) and (stopped or container["RestartCount"])
        ):
            crashed.add(service)
    return sorted(crashed)


def printable(text: str) -> str:
    """Leave out control characters. In text from an app, they could change the user's terminal.

    Also half a character, because printing that is an error, and what turns a line around.
    """
    control, half = r"\x00-\x08\x0b-\x1f\x7f-\x9f", r"\ud800-\udfff"
    turns = r"\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
    return re.sub(f"[{control}{half}{turns}]", "", text)


def app_containers(run_id: str) -> list[tuple[str, str]]:
    """List the containers of the app in this run, each with the name of its service."""
    _check_run_id(run_id)
    form = '{{.Names}} {{.Label "com.docker.compose.service"}}'
    listing = docker("ps", "--all", "--format", form, "--filter", f"label={LABEL}={run_id}")
    found = [line.partition(" ")[::2] for line in listing.splitlines()]
    # Only the automatic browser has no service, because Compose didn't start it.
    return [(name, s) for name, s in found if s and s not in (PROXY_SERVICE, DNS_SERVICE)]


def container_log(container: str, lines: int) -> str:
    """Return the last lines, without the end of very long ones. An app can write anything."""
    result = _run(["docker", "logs", "--tail", str(lines), container])
    text = printable(result.stdout + result.stderr)
    return "\n".join(line[:MAX_LOG_LINE] for line in text.split("\n"))


def app_logs(run_id: str, lines: int = 20, only: Container[str] | None = None) -> str:
    """Return the last log lines of every container except our own, or of `only` some services."""
    return "\n".join(
        f"--- {service} ---\n{container_log(container, lines).strip()}"
        for container, service in app_containers(run_id)
        if only is None or service in only
    )


def read_secret(run_id: str, container: str, path: str) -> str | None:
    """Read a small file that the app made in its own container. Return None if there is none.

    The path comes from the log, so it can be anything. `docker cp` never leads outside the
    container and runs nothing in it. It first tells what the file is, so a folder, a link or a
    large file is never read.
    """
    if container not in [name for name, _ in app_containers(run_id)]:
        raise ValueError(f"not a container of the app in this run: {container!r}")
    with subprocess.Popen(
        ["docker", "cp", f"{container}:{path}", "-"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                file = archive.next()
                if not file or not file.isreg() or file.size > MAX_SECRET_SIZE:
                    return None
                text = archive.extractfile(file).read().decode(errors="replace").strip()
        except tarfile.TarError:  # there is no such file
            return None
        finally:
            process.kill()  # don't wait for the rest of a large file
    return None if _is_the_users(run_id, text) else text


def _is_the_users(run_id: str, text: str) -> bool:
    """Tell if this text comes from one of the user's own files.

    Small files next to the compose file are mounted from a copy. We look at the text and not at the
    path, because a link in the container can lead to the same file.
    """
    try:
        copies = [
            file.read_text(errors="replace") for file in (run_dir(run_id) / COPIES_NAME).glob("*")
        ]
    except OSError:
        return True  # the app can change who may read them, and then we can't tell
    return any(text in copy for copy in copies)


def likely_cause(logs: str, changes: list[Change]) -> Change | None:
    """Guess which removed setting the app misses. It is a hint, so it may be wrong."""
    host_power = [c for c in changes if c.host_power]
    warnings = [c for c in changes if c.warning]
    return next(iter([*causes_in_log(logs, changes), *host_power, *warnings]), None)


# How Docker says that it could not put a volume in the place of a file. Up to at least 29.4, it
# already copies the files of the image to a new volume while it makes the container. In front of
# the place is then the folder of that container, and `merged` is a part of it for some storage.
REFUSED_MOUNT = re.compile(
    r'to rootfs at \\*"(?P<start>[^"\\]+)'
    r"|source /.*?(?:overlay2|fuse-overlayfs)/[0-9a-f]{64}/merged(?P<merged>/.+?) is not directory"
    r"|source /.*?/[0-9a-f]{64}(?P<copy>/.+?) is not directory"
)


def refused_mount(error: str, changes: list[Change], refused_by: Container[str]) -> Change | None:
    """Return the mount that Docker could not make, if its error names the place of one.

    We put a new volume there, and that is a folder. If the image has a file in that place, Docker
    refuses to start the container. `refused_by` has the parts that it refused. Two parts can have
    a mount in the same place, and a wrong name is worse than none.
    """
    if not (found := REFUSED_MOUNT.search(error)):
        return None
    place = found[found.lastgroup]
    ends = (f", {place} starts empty", f" at {place} is replaced by a new empty one")
    mounts = [c for c in changes if c.key == "volumes" and c.what.endswith(ends)]
    return next((c for c in mounts if c.service in refused_by), None)


# A program that is not in the image. With a path, it can be a script in a folder of the user.
NO_PROGRAM = re.compile(
    r"executable file not found|command not found|\bsh: (?:(?:line )?\d+: )?[^\s:/]+: not found",
    re.IGNORECASE,
)


def causes_in_log(logs: str, changes: list[Change]) -> list[Change]:
    """List the removed settings that fit with an error in the log, the best guess first."""
    host_power = [c for c in changes if c.host_power]
    warnings = [c for c in changes if c.warning]
    by_key = {c.key: c for c in reversed(changes)}

    guesses = []
    if re.search(r"/run/secrets", logs):
        guesses.append(by_key.get("secrets"))
    if re.search(r"permission denied|not permitted", logs, re.IGNORECASE):
        guesses += host_power
    if re.search(r"no such file|not found|is a directory", NO_PROGRAM.sub("", logs), re.I):
        guesses += [c for c in warnings if c.key == "volumes"] + [by_key.get("configs")]
    if re.search(r"not set|required|missing|undefined", logs, re.IGNORECASE):
        guesses.append(by_key.get("env_file"))
    return [c for c in guesses if c]


# --- Cleanup ----------------------------------------------------------------


# How to list each kind of thing with its id and its name, and how to remove it. The `--volumes` is
# for volumes from an image's VOLUME line. Those don't have our label.
KINDS = (
    (("ps", "--all", "--no-trunc"), "{{.ID}} {{.Names}}", ("rm", "--force", "--volumes")),
    (("network", "ls", "--no-trunc"), "{{.ID}} {{.Name}}", ("network", "rm")),
    (("volume", "ls"), "{{.Name}} {{.Name}}", ("volume", "rm")),
)


def _labelled(listing: tuple[str, ...], form: str, label: str) -> list[tuple[str, str]]:
    """List the id and the name of everything with this label."""
    lines = docker(*listing, "--format", form, "--filter", f"label={label}").splitlines()
    return [line.partition(" ")[::2] for line in lines]


def _has_our_name(names: str, run_id: str) -> bool:
    # A label alone proves nothing: an image can have one too, and then a live app gets it. One
    # container can have more names. The ones with a slash belong to another container.
    ours = f"unlatched-{run_id}"
    return any(name.startswith(ours) and "/" not in name for name in names.split(","))


def _docker_id() -> str:
    """Return the ID of the Docker that is selected now, or nothing if that isn't clear."""
    with contextlib.suppress(SandboxError):
        info = _run(["docker", "info", "--format", "{{.ID}}"], timeout=ID_TIMEOUT)
        found = info.stdout.strip()
        if re.fullmatch(r"[A-Za-z0-9:._-]{1,200}", found):
            return found
    return ""


def _saved_docker(run_id: str) -> str:
    """Return the ID of the Docker of this run. A run of an older version doesn't have one."""
    file = _docker_file(run_id)
    return file.read_text() if file.exists() else ""


def _is_selected(home: str, run_id: str) -> bool:
    """Tell if the Docker with this ID is selected now. Stop if that is surely another one.

    Without an ID to compare with, we have to believe that it is this one.
    """
    now = _docker_id() if home else ""
    if home and now and home != now:
        raise SandboxError(
            f"Only the recordings and other files of run {run_id} were removed, and not its "
            "sandbox, because another Docker is selected now. Select the right one again with "
            f"`docker context use` or DOCKER_HOST, and run `unlatched clean {run_id}`. If that "
            f"Docker is gone or was installed again, delete {_docker_file(run_id)} first."
        )
    return home == now


def cleanup(run_id: str) -> None:
    """Remove everything from one run, and nothing else."""
    try:
        _remove_run(run_id)
    except OSError as error:
        raise SandboxError(
            f"Could not remove everything from run {run_id}, in {run_dir(run_id)}: "
            f"{error.strerror or error}"
        ) from None


def _remove_run(run_id: str) -> None:
    folder = run_dir(run_id)
    untouched = run_id in _untouched
    try:
        _remove_docker_objects(run_id)
    except SandboxError as error:
        # Only remove the empty folder if we know nothing was ever created in Docker for this run.
        # Otherwise Rule 4 applies: keep the folder so `clean` still knows this run is ours.
        if untouched and str(error) in (NO_DOCKER, DOCKER_DENIED, DOCKER_UNREACHABLE):
            _untouched.discard(run_id)
            if folder.exists():
                shutil.rmtree(folder)
            raise
        # Then the folder has to stay, because it tells `clean` that this run is ours, and in which
        # Docker it is. But nothing else in it: the recordings have sessions.
        for path in folder.iterdir() if folder.exists() else []:
            if path == _docker_file(run_id):
                continue
            # Of a link, only the link itself.
            is_folder = path.is_dir() and not path.is_symlink()
            shutil.rmtree(path) if is_folder else path.unlink()
        raise
    _untouched.discard(run_id)
    if folder.exists():
        shutil.rmtree(folder)


def _remove_docker_objects(run_id: str) -> None:
    _check_run_id(run_id)
    home, seen, error = _saved_docker(run_id), False, None
    # After Ctrl+C, Docker can still be busy creating the first network or the last container, so
    # look again until there was nothing two times.
    found = True
    for _ in range(11):
        found_before, found = found, False
        for listing, form, remove in KINDS:
            labelled = _labelled(listing, form, f"{LABEL}={run_id}")
            ids = [thing for thing, name in labelled if _has_our_name(name, run_id)]
            if ids:
                found = True
                if listing[0] == "network" and not seen:
                    # A run only has those in its own Docker, so this is the one, also with a new
                    # ID. Look now, because while we remove them another one can be selected.
                    home, seen = _docker_id() or home, True
                try:
                    docker(*remove, *ids)
                except SandboxError as problem:
                    error = problem
        if not found and not found_before:
            # Nothing is left, or this is another Docker.
            if not _is_selected(home, run_id) and not seen:
                raise SandboxError(
                    f"Found no sandbox of run {run_id}, but could not see if this is the Docker "
                    f"where it was. Try `unlatched clean {run_id}` again. If this keeps happening "
                    f"and you use only one Docker, delete {_docker_file(run_id)} first."
                )
            return
        time.sleep(0.3)
    raise SandboxError(f"Could not remove everything from run {run_id}. {error or ''}")


def leftover_runs() -> list[str]:
    """List the runs that are not removed completely.

    Every run makes its folder first and removes it last. Only we make those, so a run without a
    folder is not one of ours, whatever a label says.
    """
    if not _runs_dir().is_dir():
        return []
    folders = [p.name for p in _runs_dir().iterdir() if p.is_dir() and not p.is_symlink()]
    return sorted(name for name in folders if re.fullmatch(r"[0-9a-f]{12}", name))


def not_ours() -> list[str]:
    """List what has our label, but nothing that proves that we made it."""
    runs = leftover_runs()
    found = [name for listing, form, _ in KINDS for _, name in _labelled(listing, form, LABEL)]
    return sorted(name for name in found if not any(_has_our_name(name, run) for run in runs))
