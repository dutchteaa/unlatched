"""Turn a parsed compose file into a version that is safe to start.

Nothing here runs Docker or writes a file. It only looks at files on disk to decide whether they
may be copied. The input is the output of `docker compose config --format json`, in which Compose
writes every `$` as `$$`. We leave that as it is, because our own file is read by Compose again.
"""

import json
import os
import pwd
import re
import socket
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from ipaddress import IPv4Interface, IPv6Address
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

import yaml

LABEL = "dev.unlatched.run"
APP_NETWORK = "app"
OUTSIDE_NETWORK = "outside"
PROXY_SERVICE = "unlatched-proxy"
PROXY_PORT = 8080
DNS_SERVICE = "unlatched-dns"
# If the app answers to one of these, our own containers can end up there by mistake. DNS doesn't
# see capitals. The long ones are what Docker calls the containers of a run, such as the browser.
OUR_NAMES = re.compile(rf"({PROXY_SERVICE}|{DNS_SERVICE}|unlatched-[0-9a-f]{{12}}-.*)", re.I)
RECORDING_NAME = "requests.jsonl"
LOOKUPS_NAME = "lookups.jsonl"
COPIES_NAME = "files"
# Version 12.3.2. Pinned by digest, so nobody can swap the image under us.
PROXY_IMAGE = (
    "mitmproxy/mitmproxy@sha256:1287b9c8624fb66542863408db36775f990404ad3963df85557ad430057e7687"
)
MAX_FILE_SIZE = 1024 * 1024
PROXY_MEMORY = 2 * 1024**3
# Mail, SSH, DNS, message queues and databases.
NOT_A_WEBSITE = {21, 22, 25, 53, 143, 465, 587, 993, 1433, 1883, 2222, 3306, 5432, 5672, 6379}
NOT_A_WEBSITE |= {8883, 9092, 11211, 27017}
# Next to another web port of the same service, these almost always have the same pages.
HTTPS_PORTS = {443, 8443}

# `internal` alone still lets the app reach services on the host through the bridge address.
ISOLATED_NETWORK = {
    "internal": True,
    "enable_ipv6": False,
    "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
}
# The proxy needs this network for its port. Without the address of the host on what it sends, no
# answer from the internet can find the way back. An app that breaks into it can still send
# something, but it gets nothing.
PORT_NETWORK = {"driver_opts": {"com.docker.network.bridge.enable_ip_masquerade": "false"}}
# With raw sockets an app can still send packets to the host's link-local address on the bridge.
DROPPED_CAPABILITIES = ["NET_RAW"]

COPIED_KEYS = (
    "image",
    "command",
    "entrypoint",
    "environment",
    "expose",
    "healthcheck",
    "depends_on",
    "working_dir",
    "user",
    "tmpfs",
    "shm_size",
)
MAX_RESTARTS = 8  # Docker waits longer each time, so this takes about 25 seconds
COPIED_ULIMITS = ("nofile", "nproc", "memlock", "core", "stack")
# With one of these, a program can go before all others on this computer.
HOST_POWER_ULIMITS = ("rtprio", "rttime", "nice")
# These get their own handling below, so they are not reported as "any other key".
HANDLED_KEYS = ("ports", "container_name", "networks", "volumes", "env_file", "build", "ulimits")
# These have logins or keys in them. The same goes for `.docker/config.json`.
PRIVATE_NAMES = {".ssh", ".gnupg", ".aws", ".kube", ".git", ".netrc", ".pgpass", ".npmrc"}
PRIVATE_NAMES |= {".pypirc", ".git-credentials"}
# Always a file in an image, also if this computer doesn't have it. So never an empty volume.
TIME_ZONE = ("/etc/localtime", "/etc/timezone")
HOST_POWER_KEYS = ("privileged", "cap_add", "devices", "device_cgroup_rules", "use_api_socket")
HOST_NAMESPACE_KEYS = ("network_mode", "pid", "ipc", "uts", "userns_mode", "cgroup")


class ComposeError(Exception):
    """The compose file can't be used. The message is shown to the user."""


@dataclass(frozen=True)
class Change:
    """One difference between the user's file and the sandbox version."""

    service: str
    key: str
    what: str
    warning: bool = False  # likely to change how the app behaves
    host_power: bool = False  # the app asks for control over the host


@dataclass(frozen=True)
class FileCopy:
    source: Path
    target: Path
    identity: tuple[int, int]  # of the file that we checked, because the name can get another one


@dataclass(frozen=True)
class RealAddress:
    service: str
    key: str
    value: str  # only to show it
    suggestion: str


@dataclass(frozen=True)
class BuiltImage:
    """A local image that the user built."""

    name: str  # for the report. Without an `image:` line, it is `<project>-<service>`
    date: str  # YYYY-MM-DD, when it was built


@dataclass
class Sandbox:
    compose: dict
    changes: list[Change] = field(default_factory=list)
    copies: list[FileCopy] = field(default_factory=list)


def check_files(path: Path) -> dict[Path, bytes]:
    """Check a compose file and every file that it extends, before Compose reads them.

    Compose can also get them from a server, or from the folder of a live app with its settings. So
    only files in the folder of the compose file are allowed.

    Return what is in each file. Compose has to read that, because the files can change after this.
    """
    todo, seen = [path], {}
    while todo:
        file = todo.pop()
        if file in seen:
            continue
        seen[file] = _read(file, None if file == path else path.parent)
        if len(seen) > 100:  # a link to its own folder gives new names without an end
            raise ComposeError("This compose file extends too many other files.")
        extended = check_raw(seen[file].decode())
        todo += [_extended_file(name, file, path.parent) for name in extended]
    return seen


def _read(file: Path, folder: Path | None) -> bytes:
    """Read a file that still has to be in this folder. A pipe or a device never ends."""

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NONBLOCK)

    with open(file, "rb", opener=opener) as opened:
        if not stat.S_ISREG(os.fstat(opened.fileno()).st_mode):
            raise ComposeError(f"{file} is not a normal file.")
        # `_extended_file` looked at the name, and that can be a link to another place by now.
        real = Path(os.readlink(f"/proc/self/fd/{opened.fileno()}"))
        if folder and not real.is_relative_to(folder.resolve()):
            raise ComposeError(f"{file} changed while we read it. Please start again.")
        content = opened.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise ComposeError(f"{file} is larger than 1 MB, and that is too large for this test.")
    return content


def _extended_file(name: str, extended_by: Path, folder: Path) -> Path:
    """Find this file the way Compose does, or explain why it can't be used."""
    advice = "Copy what you need from it into your compose file."
    if "$" in name:
        raise ComposeError(
            f"This file uses `extends` with {name!r}. That has a variable in it, so we can't tell "
            "which file it is. Write the name itself."
        )
    # Compose has its own ideas about `~`, and about what is an address: also `github.com/a/b`,
    # even if there is a file with that name. So only a name that can mean one thing is allowed.
    if not PLAIN_FILE.fullmatch(name):
        raise ComposeError(
            f"This file uses `extends` with {name!r}. That is not the plain name of a file in the "
            "folder of the compose file, such as `./base.yml` or `./web/base.yml`. If a folder has "
            f"a dot in its name, put `./` in front. {advice}"
        )
    # With a link in the path, `..` can lead to two places. Then we can't tell which one it is.
    file = Path(os.path.normpath(extended_by.parent / name))
    real = file.resolve()
    if real != (extended_by.parent / name).resolve():
        raise ComposeError(f"This file uses `extends` with `{name}`, through a link. {advice}")
    if not real.is_relative_to(folder.resolve()):
        raise ComposeError(
            f"This file uses `extends` with `{name}`, which is outside the folder of the compose "
            f"file and can have the settings of a real app. {advice}"
        )
    # Compose makes the name shorter first, and what is left can be an address again.
    if os.path.relpath(file, folder).lower().startswith("github.com" + os.sep):
        raise ComposeError(
            f"This file uses `extends` with `{name}`, and Compose takes `github.com` for a "
            f"website. {advice}"
        )
    if _is_env_file(file.name) or _is_env_file(real.name):
        raise ComposeError(f"`extends` can't use `{name}`, because it can hold real secrets.")
    if not real.is_file():
        raise ComposeError(f"This file uses `extends` with `{name}`, but there is no such file.")
    return file


# First `./` or `../`, and then normal names. A folder with a dot in it can be the name of a server,
# unless there is a `./` in front of it.
PLAIN_FILE = re.compile(r"((\.\.?/)+(\.?\w[\w.-]*/)*|(\.?[\w-]+/)*)\.?\w[\w.-]*", re.ASCII)
# Compose decodes a key with another tag, such as `!!binary`, and then it can be a key that we
# didn't see. The other ones here can never become a word.
PLAIN = {f"tag:yaml.org,2002:{kind}" for kind in ("str", "int", "float", "bool", "null")}
PLAIN |= {f"tag:yaml.org,2002:{kind}" for kind in ("merge", "timestamp", "value")}


def check_raw(text: str) -> list[str]:
    """Refuse what we can't check, before Compose sees the file. Return the files it extends.

    That is `include:`, because an included file loads the `.env` from its own folder, even when we
    tell Compose not to use one. And `label_file:`, because Compose reads that file at once.

    We look at the YAML nodes instead of loading the values, because Compose has its own tags such
    as `!reset` that a normal YAML loader rejects.
    """
    try:
        documents = [d for d in yaml.compose_all(text, Loader=yaml.SafeLoader) if d]
    except yaml.YAMLError as error:
        raise ComposeError(f"This is not a valid YAML file:\n{error}") from error
    except RecursionError:
        raise ComposeError("This file has too many lists or keys inside each other.") from None
    if not documents or not all(isinstance(d, yaml.MappingNode) for d in documents):
        raise ComposeError("This does not look like a compose file.")
    mappings = [mapping for document in documents for mapping in _mappings(document)]
    for key in [key for mapping in mappings for key, _ in mapping.value]:
        _refuse_unusual(key)
    if any(key == "include" for document in documents for key, _ in _pairs(document)):
        raise ComposeError(
            "This file uses `include:`, which can load your real settings from other folders. "
            "Put the services you want to test in one file and try again."
        )
    if any(key.value == "label_file" for mapping in mappings for key, _ in mapping.value):
        raise ComposeError(
            "This file uses `label_file:`. Compose would read that file, and it can be a real one "
            "of yours. Remove that line and try again: the test doesn't need it."
        )
    extends = [value for m in mappings for key, value in _pairs(m) if key == "extends"]
    files = [value for node in extends for key, value in _pairs(node) if key == "file"]
    for file in files:
        _refuse_unusual(file)
    return [file.value for file in files]


def _refuse_unusual(node: yaml.Node) -> None:
    # Compose merges every key with the tag of `<<`, whatever its name is. We only follow `<<`.
    hidden_merge = node.tag == "tag:yaml.org,2002:merge" and node.value != "<<"
    if not isinstance(node, yaml.ScalarNode) or node.tag not in PLAIN or hidden_merge:
        raise ComposeError(
            f"Line {node.start_mark.line + 1} of this file is written in an unusual way, so we "
            "can't tell how Docker reads it. Write it as normal text."
        )


def _mappings(document: yaml.Node) -> Iterator[yaml.MappingNode]:
    """Yield every mapping in a file once. With `&` and `*`, one can be in many places."""
    todo, seen = [document], set()
    while todo:
        node = todo.pop()
        if id(node) in seen or isinstance(node, yaml.ScalarNode):
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            yield node
            todo += [part for pair in node.value for part in pair]
        else:
            todo += node.value


def _pairs(node: yaml.Node) -> Iterator[tuple[str, yaml.Node]]:
    """Yield the keys and values of a mapping, including the ones merged in with `<<`."""
    todo, seen = [node], set()
    while todo:
        node = todo.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            todo += node.value
        elif isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if key.value == "<<":
                    todo.append(value)
                else:
                    yield key.value, value


def env_file_paths(project: dict) -> dict[str, list[str]]:
    """Return the `env_file:` paths per service. We list these files but never read them."""
    return {
        name: [_unescape(entry["path"]) for entry in service["env_file"]]
        for name, service in project["services"].items()
        if service.get("env_file")
    }


def build_sandbox(
    project: dict,
    *,
    compose_dir: Path,
    run_id: str,
    run_dir: Path,
    test_env: dict[str, str] | None = None,
    replacements: dict[tuple[str, str], str] | None = None,
    built: dict[str, BuiltImage] | None = None,
    home: str = "",
) -> Sandbox:
    """Build a new compose file from the keys we allow, and list everything that changed.

    `test_env` holds the values from the user's `--env-file`, as Compose wrote them.
    `replacements` maps (service, variable) to what the user typed.
    `built` maps services to the local image that the user built.
    `home` is the folder that Compose used for `~`. The user has to see what they wrote themselves.
    """
    labels = {LABEL: run_id}
    sandbox = Sandbox(
        {
            "services": {},
            "networks": {APP_NETWORK: {**ISOLATED_NETWORK, "labels": labels}},
            "volumes": {},
        }
    )
    env_files = {Path(p).resolve() for paths in env_file_paths(project).values() for p in paths}
    mounts = _Mounts(sandbox, compose_dir, run_dir, env_files, labels)

    built_images = built or {}
    for name, original in project["services"].items():
        if is_an_address(name):
            raise ComposeError(
                f"The service name `{name}` is also an address, and that can lead to your real app "
                "or another server. Rename it first."
            )
        for other in (name, *_aliases(original)):
            if OUR_NAMES.fullmatch(other):
                raise ComposeError(
                    f"The name `{other}` of service `{name}` is one of unlatched itself. Rename it "
                    "first."
                )
        if not original.get("image") and not original.get("build"):  # it has a `provider:`
            raise ComposeError(
                f"Service `{name}` is started by another program (`provider:`), and unlatched "
                "can't do that. Give it an `image:` for the test, or remove it."
            )
        if not original.get("image"):
            raise ComposeError(
                f"Service `{name}` is built from source. Build it first with "
                "`docker compose build`."
            )
        service = {key: original[key] for key in COPIED_KEYS if original.get(key) is not None}
        environment = _environment(name, original, test_env or {}, replacements or {})
        limits = original.get("ulimits") or {}
        if copied := {key: limits[key] for key in COPIED_ULIMITS if key in limits}:
            service["ulimits"] = copied
        service.pop("environment", None)
        if environment:
            service["environment"] = environment
        if volumes := mounts.convert(name, original.get("volumes") or []):
            service["volumes"] = volumes
        service["networks"] = {APP_NETWORK: {"aliases": _aliases(original)}}
        service["cap_drop"] = DROPPED_CAPABILITIES
        if restarts := _restarts(original.get("restart")):
            # Some apps stop until their database is ready. `stop_restarts` turns this off again.
            service["restart"] = f"on-failure:{restarts}"
        # Docker copies the host's search domain into containers, which can name the user's network.
        service["dns_search"] = ["."]
        service["labels"] = labels
        sandbox.compose["services"][name] = service
        sandbox.changes += _dropped_keys(name, original, built_images.get(name))
    if home:
        sandbox.changes = [replace(c, what=c.what.replace(home, "~")) for c in sandbox.changes]
    # These texts come from the file, so they can hold anything. Each one stays on its own line.
    sandbox.changes = [
        replace(c, service=one_line(c.service), key=one_line(c.key), what=one_line(c.what))
        for c in sandbox.changes
    ]
    return sandbox


def one_line(text: str) -> str:
    """Return this text without new lines, control characters or anything that nobody can see."""
    return "".join(c for c in " ".join(text.split()) if c.isprintable())


def _gives_power(key: str, value) -> bool:
    """Tell if this setting would let the app do something to this machine."""
    if key == "security_opt":
        # This key can also take power away, such as with `no-new-privileges`.
        return any("unconfined" in option or "disable" in option for option in value)
    return key in HOST_POWER_KEYS or (key in HOST_NAMESPACE_KEYS and value == "host")


def is_an_address(name: str) -> bool:
    """Tell if Linux reads this name as an address, such as `127.1`, `2886795265` or `[::1]`."""
    host = name.rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "localhost" in host.lower().split("."):  # also `localhost.localdomain`
        return True
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        pass
    try:
        # IPv6 addresses can carry a zone id after `%`, such as `fe80::1%25eth0`.
        IPv6Address(host.partition("%")[0])
    except ValueError:
        return False
    return True


def only_docker_knows(address: str) -> bool:
    """Tell if this address only means something between containers, such as `http://notes:8000`.

    A name with a dot can also be a public one that is in the compose file as an alias. At home,
    the browser then goes to that place, as with every other server on the internet.
    """
    # A trailing dot (`notes.`) is the DNS root, not a public domain.
    name = (urlsplit(address).hostname or "").strip(".")
    return "." not in name or is_an_address(name)


def _environment(name: str, original: dict, test_env: dict, replacements: dict) -> dict:
    # A variable without a value means "take it from my shell", so it has to go.
    environment = {k: v for k, v in (original.get("environment") or {}).items() if v is not None}
    if original.get("env_file"):
        environment = {**test_env, **environment}
    for (service, key), value in replacements.items():
        if service == name:
            environment[key] = _escape(value)
    return environment


def _aliases(service: dict) -> list[str]:
    """Collect the old names, because apps use them as hostnames (`DB_HOST=my_db`)."""
    names = [service["container_name"]] if service.get("container_name") else []
    for network in (service.get("networks") or {}).values():
        names += (network or {}).get("aliases") or []
    return list(dict.fromkeys(names))


def _restarts(policy) -> int:
    """Return how many times this service may start again if it stops with an error."""
    name, _, most = policy.partition(":") if isinstance(policy, str) else ("", "", "")
    if name not in ("always", "unless-stopped", "on-failure") or not re.fullmatch("[0-9]*", most):
        return 0
    return min(int(most or 0) or MAX_RESTARTS, MAX_RESTARTS)  # 0 means "without an end"


def _dropped_keys(name: str, service: dict, built: BuiltImage | None = None) -> list[Change]:
    changes = []
    if built is None:
        what = f"{service['image']}, downloaded if it is not on this computer yet"
        changes.append(Change(name, "image", what))
    if service.get("ports"):
        changes.append(Change(name, "ports", "not published, you open the sandbox address instead"))
    if service.get("env_file"):
        paths = ", ".join(_unescape(entry["path"]) for entry in service["env_file"])
        changes.append(Change(name, "env_file", f"not read: {paths}", warning=True))
    if service.get("container_name"):
        changes.append(Change(name, "container_name", "kept as a hostname only"))
    if set(service.get("networks") or {}) - {"default"}:
        changes.append(Change(name, "networks", "replaced by one isolated network"))
    if built is not None:
        when = f" on {built.date}" if built.date else ""
        changes.append(
            Change(
                name,
                "build" if service.get("build") else "image",
                f"uses the image `{built.name}` that you built{when}. Everything that your "
                "Dockerfile copied or set is in it, so maybe also your .env. Build it again "
                "if you changed something",
            )
        )
    elif service.get("build"):
        # Many projects publish their image and also keep `build:` in the same file, so we
        # don't refuse. Warn clearly in case the name is only meant for a local build.
        changes.append(
            Change(
                name,
                "build",
                f"not built; downloads `{service['image']}` if it is not on this computer "
                "yet. If you build it yourself, run `docker compose build` first so Docker "
                "doesn't download someone else's image with that name",
                warning=True,
            )
        )
    for limit in service.get("ulimits") or {}:
        if limit not in COPIED_ULIMITS:
            power = limit in HOST_POWER_ULIMITS
            changes.append(Change(name, f"ulimits.{limit}", "removed", host_power=power))
    for key, value in service.items():
        if key in COPIED_KEYS or key in HANDLED_KEYS or not value:
            continue
        what = "removed"
        if key == "restart" and (restarts := _restarts(value)):
            what = f"only while the app starts, and at most {restarts} times"
        changes.append(Change(name, key, what, host_power=_gives_power(key, value)))
    return changes


def _has_a_home(folder: Path) -> bool:
    """Tell if this is the home folder of a user, or a folder above one."""
    homes = [str(Path.home()), *(user.pw_dir for user in pwd.getpwall())]
    return any(Path(os.path.realpath(home)).is_relative_to(folder) for home in homes if home)


class _Mounts:
    """Replace every volume and bind mount. Remembers them, so services can still share one."""

    def __init__(self, sandbox, compose_dir, run_dir, env_files, labels):
        self.sandbox = sandbox
        # As Compose writes it: it can have a link in it, but not two slashes in front.
        self.given_dir = Path("/", *compose_dir.parts[1:])
        self.compose_dir = compose_dir.resolve()
        self.has_a_home = _has_a_home(self.compose_dir)
        self.run_dir = run_dir
        self.env_files = env_files
        self.labels = labels
        self.names: dict[tuple[str, str], str] = {}

    def convert(self, service: str, mounts: list[dict]) -> list[dict]:
        converted = (self._convert_one(service, mount) for mount in mounts)
        return [mount for mount in converted if mount]

    def _convert_one(self, service: str, mount: dict) -> dict | None:
        kind, source, target = mount["type"], _unescape(mount.get("source", "")), mount["target"]
        if kind == "tmpfs":
            return {"type": "tmpfs", "target": target}
        if kind == "bind":
            if _is_docker_socket(source, target):
                self._note(service, "docker.sock", "removed", host_power=True)
                return None
            problem = self._why_not_copy(Path(source))
            if problem is None:
                return self._copy(service, Path(source).resolve(), mount)
            if os.path.normpath(_unescape(target)) in TIME_ZONE:
                what = f"{_unescape(target)} is left out, so the app can use another time zone"
                self._note(service, "volumes", what)
                return None
            what = f"{source} is not mounted ({problem}), {_unescape(target)}"
            # An empty volume is a folder, and Docker can't put that in the place of a file. This
            # only looks at what it is and never opens it. If we can't see that, it is False.
            if os.path.isfile(source):
                what += " is the one from the image, if there is one"
                self._note(service, "volumes", what, warning=True)
                return None
            self._note(service, "volumes", f"{what} starts empty", warning=True)
        else:
            what = f"{source or 'the volume'} at {_unescape(target)} is replaced by a new empty one"
            self._note(service, "volumes", what)
        # An anonymous volume has no source and is never shared, so its own place is its name.
        key = (kind, source or f"{service}:{target}")
        return self._empty_volume(key, mount)

    def _why_not_copy(self, source: Path) -> str | None:
        """Return why this file must not be copied, or None if it may."""
        real = source.resolve()
        if not real.is_relative_to(self.compose_dir):
            return "it is outside the compose folder"
        # Check both names: a harmless looking link can point to an env file.
        if real in self.env_files or _is_env_file(source.name) or _is_env_file(real.name):
            return "it is an env file and can hold real secrets"
        if not real.exists():
            return "it does not exist"
        if real.is_dir():
            return "it is a folder"
        if not real.is_file():
            return "it is not a regular file"
        if real.stat().st_size > MAX_FILE_SIZE:
            return "it is larger than 1 MB"
        paths = [real.relative_to(self.compose_dir)]
        if source.is_relative_to(self.given_dir):
            paths.append(source.relative_to(self.given_dir))
        for path in paths:
            if PRIVATE_NAMES.intersection(path.parts) or path.match(".docker/config.json"):
                return "a file with this name or in this folder is often private"
            # Many projects have settings in `.docker/`. But in a home folder, it can be anything.
            if self.has_a_home and any(part.startswith(".") for part in path.parts):
                return "a hidden file in a home folder is often private"
        return None

    def _copy(self, service: str, source: Path, mount: dict) -> dict:
        copy = next((c for c in self.sandbox.copies if c.source == source), None)
        if copy is None:
            number = len(self.sandbox.copies) + 1
            found = source.lstat()
            target = self.run_dir / COPIES_NAME / f"{number}-{source.name}"
            copy = FileCopy(source, target, (found.st_dev, found.st_ino))
            self.sandbox.copies.append(copy)
        self._note(service, "volumes", f"{source} is mounted from a copy")
        return {
            "type": "bind",
            "source": _escape(str(copy.target)),
            "target": mount["target"],
            **_read_only(mount),
            "bind": {"create_host_path": False},
        }

    def _empty_volume(self, key: tuple[str, str], mount: dict) -> dict:
        name = self.names.setdefault(key, f"vol{len(self.names) + 1}")
        self.sandbox.compose["volumes"][name] = {"labels": self.labels}
        return {"type": "volume", "source": name, "target": mount["target"], **_read_only(mount)}

    def _note(self, service: str, key: str, what: str, **flags) -> None:
        self.sandbox.changes.append(Change(service, key, what, **flags))


def _read_only(mount: dict) -> dict:
    return {"read_only": True} if mount.get("read_only") else {}


def _is_docker_socket(source: str, target: str) -> bool:
    names = {Path(source).name, Path(source).resolve().name, Path(target).name}
    return bool(names & {"docker.sock", "podman.sock"})


def _is_env_file(name: str) -> bool:
    name = name.lower()
    return name == "env" or name.startswith(".env") or name.endswith(".env")


def _escape(text: str) -> str:
    return text.replace("$", "$$")


def _unescape(text: str) -> str:
    return text.replace("$$", "$")


# --- Addresses of the real app ----------------------------------------------

# Real schemes are short. Without a maximum, this is slow for a long text without spaces.
_URL = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]{0,30})://(?P<netloc>[^/\s,;\"'?#]+)", re.IGNORECASE)
_HOST = re.compile(
    r"(?<![\w.@/:-])(?P<host>(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+|\d{1,3}(?:\.\d{1,3}){3})"
    r"(?P<port>:\d+)?(?![\w./-])",
    re.IGNORECASE,
)
_IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
# Without a scheme, `cloud.example.com` looks just like `app.settings`, so the name has to help.
_ADDRESS_KEY = re.compile(r"URL|URI|HOST|DOMAIN|ORIGIN|SITE|SERVER|ADDR", re.IGNORECASE)


def find_real_addresses(
    project: dict, public: str, own_ports: list[int] | None = None
) -> list[RealAddress]:
    """Find variables that seem to hold the address of the user's live app.

    `public` is the sandbox address (`127.0.0.1:4000`) that we suggest in its place. With
    `own_ports`, also replace the address of the app on localhost. In the user's own browser, that
    can be the live app too.
    """
    own_names = set(project["services"])
    for service in project["services"].values():
        own_names.update(_aliases(service))

    found = []
    for name, service in project["services"].items():
        for key, value in (service.get("environment") or {}).items():
            if value is None:
                continue
            value = _unescape(str(value))
            suggestion = _suggest(key, value, own_names, public, own_ports or [])
            if suggestion != value:
                found.append(RealAddress(name, key, one_line(value), suggestion))
    return found


def _suggest(key: str, value: str, own_names: set[str], public: str, own_ports: list[int]) -> str:
    def is_local(host: str) -> bool:
        # A name without a dot can only be another container.
        return host in own_names or "." not in host or host.startswith(("127.", "0.0.0.0"))

    def replace_url(match: re.Match) -> str:
        scheme, netloc = match["scheme"], match["netloc"]
        host = netloc.rpartition("@")[2].partition(":")[0]
        if is_local(host) and not local_address(f"{scheme}://{netloc}", own_ports, https=True):
            return match[0]
        if scheme.lower() in ("http", "https"):
            return f"http://{public}"
        if scheme.lower() in ("ws", "wss"):
            return f"ws://{public}"
        return f"{scheme}://{netloc.replace(host, '127.0.0.1')}"

    def replace_host(match: re.Match) -> str:
        host = match["host"]
        if is_local(host) or not (_IPV4.fullmatch(host) or _ADDRESS_KEY.search(key)):
            return match[0]
        return public if match["port"] else "127.0.0.1"

    return _HOST.sub(replace_host, _URL.sub(replace_url, value))


# --- The app's own address on localhost --------------------------------------

_LOCAL = re.compile(
    # With a scheme, or with only `//`.
    r"(?:\b(?:http|ws)(?P<secure>s)?:|(?<![\w:\\]))"
    # In JSON, a slash can have a backslash in front of it.
    r"(?:\\?/){2}(?P<host>localhost|127\.0\.0\.1)(?::(?P<port>\d+))?(?![\w:-]|\.\w)",
    re.IGNORECASE,
)


def own_ports(project: dict, entry: tuple[str, int]) -> list[int]:
    """List the ports that people use for this service: the published ones, and the one inside."""
    published = [port for port, container in _published(project) if container == entry]
    # The same number can be published for another service, and then it leads there.
    inside = [entry[1]] if entry[1] not in other_ports(project, entry) else []
    return list(dict.fromkeys([*published, *inside]))


def other_ports(project: dict, entry: tuple[str, int]) -> dict[int, tuple[str, int]]:
    """Return the published ports of the other parts of the app, and the container behind each.

    Some apps have their pages on one port, and an API that those pages use on another one.
    """
    mine = {port for port, container in _published(project) if container == entry}
    websites = _websites([container for _, container in _published(project)])
    return {
        port: container
        for port, container in reversed(_published(project))  # the first one wins
        if port not in mine and container != entry and container in websites
    }


def _websites(containers: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Leave out what a browser can't open, and HTTPS next to another web port of one service."""
    pages = [c for c in containers if c[1] not in NOT_A_WEBSITE]
    has_http = {name for name, port in pages if port not in HTTPS_PORTS}
    return [c for c in pages if not (c[1] in HTTPS_PORTS and c[0] in has_http)]


def container_ports(project: dict, entry: tuple[str, int]) -> dict[int, int]:
    """Return the port inside the container for each published port, except the one that we open."""
    return {
        port: container[1]
        for port, container in reversed(_published(project))  # the first one wins
        if container != entry and container[1] not in NOT_A_WEBSITE
    }


def published_ports(project: dict) -> set[int]:
    return {port for port, _ in _published(project)}


def _published(project: dict) -> list[tuple[int, tuple[str, int]]]:
    """List every published port with a fixed number, and where it leads: a service and a port."""
    return [
        (int(port["published"]), (name, int(port["target"])))
        for name, service in project["services"].items()
        for port in service.get("ports") or []
        if port.get("protocol", "tcp") == "tcp" and str(port.get("published", "")).isdigit()
    ]


def local_places(project: dict, entry: tuple[str, int]) -> dict[str, tuple[str, int]]:
    """Map each address on localhost, such as `localhost:3000`, to the container behind it."""
    ports = {**dict.fromkeys(own_ports(project, entry), entry), **other_ports(project, entry)}
    names = ("localhost", "127.0.0.1")
    places = {local_host(name, port): c for port, c in ports.items() for name in names}
    # Port 80 and an https address on port 443 look the same: `localhost`. Port 80 goes first,
    # unless we open the HTTPS one. Then port 80 is often only there to send people to it.
    if 443 in ports:
        for name in names:
            if name not in places or (ports[443] == entry and entry[1] in HTTPS_PORTS):
                places[name] = ports[443]
    return places


def local_host(name: str, port: int, https: bool = False) -> str:
    """Write an address the way browsers do, which leave out port 80, or 443 with https."""
    return name if port == (443 if https else 80) else f"{name}:{port}"


def local_address(text: str, ports: list[int], https: bool = False) -> str | None:
    """Find the address that the app uses for itself, such as `localhost:3000`.

    `ports` lists the ports that lead to the app, the best one first. Other ports don't count,
    because those lead to another part of the app. An address with `https://` only counts with
    `https`, because an app that speaks plain HTTP doesn't answer there.
    """
    found = []
    for match in _LOCAL.finditer(text):
        secure = bool(match["secure"])
        port = int(match["port"] or (443 if secure else 80))
        if port in ports and (https or not secure):
            found.append((ports.index(port), local_host(match["host"].lower(), port, secure)))
    return min(found, key=lambda item: item[0])[1] if found else None


# --- Which service to open --------------------------------------------------


def entry_candidates(
    project: dict, service: str | None = None, port: int | None = None
) -> list[tuple[str, int]]:
    """List the (service, port) pairs the user may want to open. One result means no question."""
    services = project["services"]
    if service is not None:
        if service not in services:
            raise ComposeError(f"There is no service `{service}`. Found: {', '.join(services)}.")
        services = {service: services[service]}

    candidates = [(n, p) for n, s in services.items() for p in _published_ports(s)]
    if not candidates:
        exposed = ((n, p) for n, s in services.items() for p in _exposed_ports(s))
        candidates = list(islice(exposed, 100_000))  # a small file can have millions of them
    if port is not None:
        candidates = [c for c in candidates if c[1] == port] or [(n, port) for n in services]
    candidates = list(dict.fromkeys(candidates))
    # Leave out what a browser can't open, but only if something else is left.
    return _websites(candidates) or candidates


def untested_ports(project: dict, *tested: tuple[str, int]) -> list[str]:
    """List the published ports that this run didn't test, such as a page to manage the database.

    Also the ones that are not a website, because the user should know that nobody looked at them.
    """
    ports = [
        (name, int(port["target"]), port.get("protocol", "tcp"))
        for name, service in project["services"].items()
        for port in service.get("ports") or []
    ]
    return [
        f"{name} on port {number}" + ("" if protocol == "tcp" else f"/{protocol}")
        for name, number, protocol in dict.fromkeys(ports)
        if protocol != "tcp" or (name, number) not in tested
    ]


def _published_ports(service: dict) -> list[int]:
    return [
        int(p["target"]) for p in service.get("ports") or [] if p.get("protocol", "tcp") == "tcp"
    ]


def _exposed_ports(service: dict) -> Iterator[int]:
    for entry in service.get("expose") or []:
        numbers, _, protocol = str(entry).partition("/")
        if protocol in ("", "tcp"):
            # A variable without a value leaves nothing, and Compose accepts any number here.
            if found := re.fullmatch(r"([0-9]{1,5})(?:-([0-9]{0,5}))?", numbers):
                first, last = found[1], found[2] or found[1]
                yield from range(int(first), min(int(last), 65535) + 1)


# --- Proxy ------------------------------------------------------------------


def add_proxy(
    compose: dict,
    *,
    run_id: str,
    addon: Path,
    recordings: Path,
    user: str,
    canary: str,
    entry: tuple[str, int],
    port: int,
    places: dict[str, tuple[str, int]] | None = None,
    only_browser: bool = False,
) -> dict:
    """Return the compose file with our proxy added: the only way in, and no way out.

    `places` maps addresses on localhost to containers. The proxy looks at the `Host` header, so
    one port on this machine is enough for all parts of the app.

    `user` is the "uid:gid" of the person who runs unlatched. The recordings hold working
    sessions, so the proxy writes them as that person into a folder nobody else can open.

    With `only_browser`, nobody but the automatic browser can use the app, until `let_people_in`.
    """
    labels = {LABEL: run_id}
    service, service_port = entry
    proxy = {
        "image": PROXY_IMAGE,
        "user": user,
        # The image normally switches to its own user first, which only works for root.
        "entrypoint": ["mitmdump"],
        "command": [
            "--mode",
            f"reverse:http://{service}:{service_port}",
            "--listen-port",
            str(PROXY_PORT),
            "--set",
            "keep_host_header=true",
            "--set",
            # Otherwise it connects before the addon could check where the name leads. An app with
            # HTTPS could also wait for that silent connection, and then answer nobody. Here and not
            # in the addon, because that can only set it when mitmproxy already listens.
            "connection_strategy=lazy",
            "--set",
            "onboarding=false",
            "--set",
            "confdir=/tmp/mitmproxy",
            "--set",
            "flow_detail=0",
            "--scripts",
            "/unlatched/addon.py",
        ],
        "environment": {
            "UNLATCHED_UPSTREAM": f"{service}:{service_port}",
            "UNLATCHED_PLACES": _escape(json.dumps(places or {})),
            "UNLATCHED_ONLY_BROWSER": "1" if only_browser else "",
            "UNLATCHED_CANARY": canary,
            "UNLATCHED_RECORDING": f"/unlatched/recordings/{RECORDING_NAME}",
        },
        "ports": [f"127.0.0.1:{port}:{PROXY_PORT}"],
        "volumes": [
            {**_our_mount(addon, "/unlatched/addon.py"), "read_only": True},
            _our_mount(recordings, "/unlatched/recordings"),
        ],
        "networks": {APP_NETWORK: {}, OUTSIDE_NETWORK: {}},
        "dns_search": ["."],
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "labels": labels,
    }
    return {
        **compose,
        "services": {**compose["services"], PROXY_SERVICE: proxy},
        "networks": {**compose["networks"], OUTSIDE_NETWORK: {**PORT_NETWORK, "labels": labels}},
    }


def _our_mount(source: Path, target: str) -> dict:
    return {
        "type": "bind",
        "source": _escape(str(source)),
        "target": target,
        "bind": {"create_host_path": False},
    }


# --- DNS server -------------------------------------------------------------


def add_dns(compose: dict, *, run_id: str, script: Path, notes: Path, user: str) -> dict:
    """Return the compose file with our DNS server added, which writes down what the app looks up.

    The proxy could do this too, but that one is also on a normal network. One mistake there would
    send the names to the internet. A container without a way out can't make that mistake.
    """
    dns = {
        "image": PROXY_IMAGE,  # it has Python, and it is already downloaded
        "user": user,
        "entrypoint": ["python3", "/unlatched/lookups.py"],
        "environment": {"UNLATCHED_LOOKUPS": f"/unlatched/notes/{LOOKUPS_NAME}"},
        "volumes": [
            {**_our_mount(script, "/unlatched/lookups.py"), "read_only": True},
            _our_mount(notes, "/unlatched/notes"),
        ],
        "networks": {APP_NETWORK: {}},
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "labels": {LABEL: run_id},
    }
    return {**compose, "services": {**compose["services"], DNS_SERVICE: dns}}


def add_limits(compose: dict, memory: int) -> dict:
    """Return the compose file with limits, so no container can use up this computer.

    They are wide, because heavy apps have to start too. `memory` is what this computer has.
    """
    most = memory * 3 // 4
    services = {}
    for name, service in compose["services"].items():
        services[name] = {
            **service,
            # A request can still make the proxy use a lot of memory, for example a packed upload.
            "mem_limit": min(PROXY_MEMORY, most) if name == PROXY_SERVICE else most,
            "pids_limit": 8192,  # programs and threads together
            # If the memory is full, Linux stops these first, and not the programs of the user.
            "oom_score_adj": 1000,
            "logging": {"driver": "json-file", "options": {"max-size": "50m"}},
        }
    return {**compose, "services": services}


def use_dns(compose: dict, address: IPv4Interface, secret: str) -> dict:
    """Let all other containers ask our DNS server. They still find each other through Docker.

    Also the proxy. That one is on a normal network too, and a DNS server there can know the live
    app of the user by the same name. It also gets to know the network of the app, and it never
    connects to anything outside that. With the secret of this run, it knows our own requests, and
    we know its answers.
    """
    services = {
        name: service if name == DNS_SERVICE else {**service, "dns": [str(address.ip)]}
        for name, service in compose["services"].items()
    }
    proxy = services[PROXY_SERVICE]
    ours = {"UNLATCHED_NETWORK": str(address.network), "UNLATCHED_SECRET": secret}
    services[PROXY_SERVICE] = {**proxy, "environment": {**proxy["environment"], **ours}}
    return {**compose, "services": services}


def all_settings(compose: dict) -> str:
    """Return the values of all environment variables, to search in."""
    return "\n".join(value for _, value in named_settings(compose))


def named_settings(compose: dict) -> list[tuple[str, str]]:
    """Return the name and the value of every environment variable."""
    return [
        (name, _unescape(str(value)))
        for service in compose["services"].values()
        for name, value in (service.get("environment") or {}).items()
    ]


def private_values(compose: dict) -> list[tuple[str, str]]:
    """Return everything from the user's file that the app can show, with a name for it."""
    values = named_settings(compose)
    for service in compose["services"].values():
        test = (service.get("healthcheck") or {}).get("test")
        for command in (service.get("command"), service.get("entrypoint"), test):
            words = command if isinstance(command, list) else [command or ""]
            values += [("command", _unescape(word)) for word in words]
    return values


def own_names(compose: dict) -> set[str]:
    """List every name that a container in the sandbox has."""
    names = set(compose["services"])
    for service in compose["services"].values():
        names.update(service["networks"][APP_NETWORK].get("aliases") or [])
    return names
