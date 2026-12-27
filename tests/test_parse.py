"""Reading the user's compose file without touching their real settings."""

import contextlib
import ctypes
import json
import os
import random
import re
import resource
import shutil
import socket
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from unlatched import sandbox
from unlatched.compose import ComposeError, check_files
from unlatched.sandbox import parse_compose

pytestmark = pytest.mark.docker


@pytest.fixture
def write(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()

    def _write(text, name="docker-compose.yml"):
        path = folder / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
        return path

    return _write


def environment(parsed):
    return parsed.project["services"]["web"]["environment"]


def test_the_real_env_file_and_shell_are_not_used(write, monkeypatch):
    monkeypatch.setenv("FROM_SHELL", "real")
    write("FROM_DOTENV=real", ".env")
    path = write(
        "services: {web: {image: a, environment: "
        "{A: '${FROM_DOTENV:-x}', B: '${FROM_SHELL:-x}', FROM_SHELL: }}}"
    )
    assert environment(parse_compose(path)) == {"A": "x", "B": "x", "FROM_SHELL": None}


def test_the_path_of_the_user_is_not_used(write, monkeypatch):
    # It often has their name in it, and `${PATH}` would put that in the app and in the report.
    monkeypatch.setenv("PATH", f"/home/zebra/bin:{os.environ['PATH']}:/home/zebra/.cargo/bin")
    path = write("services: {web: {image: a, environment: {A: '${PATH}'}}}")
    found = environment(parse_compose(path))["A"].split(":")
    assert "/usr/bin" in found
    assert not [folder for folder in found if "zebra" in folder]


def test_docker_can_be_in_a_folder_of_its_own(write, tmp_path, monkeypatch):
    own = tmp_path / "docker" / "bin"
    own.mkdir(parents=True)
    (own / "docker").symlink_to(shutil.which("docker"))
    monkeypatch.setattr(sandbox, "SYSTEM_PATH", "/nowhere")
    monkeypatch.setenv("PATH", f"{own}:{os.environ['PATH']}")
    assert parse_compose(write("services: {web: {image: a}}")).project["name"] == "app"


def test_a_file_that_is_wrong_without_its_values_says_so_first(write):
    # Someone with a good .env doesn't know that we never read it.
    path = write("services: {web: {image: a, volumes: ['${DATA}:/data']}}")
    with pytest.raises(ComposeError) as error:
        parse_compose(path)
    advice, _, raw = str(error.value).partition("Compose can't read this file")
    assert "DATA" in advice and "--env-file" in advice and "one NAME=value per line" in advice
    assert "invalid spec" in raw
    parse_compose(path, write("DATA=/srv/x", "test.txt"))
    # Another mistake has nothing to do with values.
    with pytest.raises(ComposeError) as error:
        parse_compose(write("services: {web: {image: a, volumes: [':/data']}}"))
    assert "--env-file" not in str(error.value)


def test_service_env_files_are_listed_but_not_read(write):
    write("SECRET=real", "app.env")
    parsed = parse_compose(write("services: {web: {image: a, env_file: app.env}}"))
    assert "real" not in str(parsed)
    assert parsed.project["services"]["web"]["env_file"][0]["path"].endswith("/app.env")


def test_missing_required_variables_are_all_listed(write):
    path = write("services: {web: {image: '${IMG:?}', environment: {A: '${PASS?no}', B: $OPT}}}")
    with pytest.raises(ComposeError, match=r"IMG, PASS\b.*--env-file") as error:
        parse_compose(path)
    assert "OPT" not in str(error.value)


def test_optional_variables_without_a_value_are_reported(write):
    path = write("services: {web: {image: a, environment: {A: '$OPT', B: '${C:-c}', D: '$E'}}}")
    parsed = parse_compose(path, write("E=1", "test.txt"))
    assert parsed.blank_variables == ["OPT"]


def test_images_with_an_empty_variable_in_their_name_are_known(write):
    path = write(
        "x-base: &base {image: 'example.com/me/app:${VERSION}'}\n"
        "services: {web: *base, two: {image: 'app:1$SUFFIX'}, three: {image: 'app:${V:-3}'},"
        " four: {image: 'app:4', environment: {A: '$VERSION'}}, five: {image: 'five:$GIVEN'}}"
    )
    images = {"example.com/me/app:": ["VERSION"], "app:1": ["SUFFIX"]}
    assert parse_compose(path, write("GIVEN=5", "test.txt")).empty_in_image == images
    # A line without a value in the file with test values is just as empty.
    images["five:"] = ["GIVEN"]
    assert parse_compose(path, write("GIVEN=", "test.txt")).empty_in_image == images


def test_test_values_are_used(write):
    values = write("PASS=a b\nQUOTED='c$d'\n", "test-values.txt")
    path = write("services: {web: {image: a, environment: {A: '${PASS:?}'}}}")
    parsed = parse_compose(path, values)
    assert environment(parsed) == {"A": "a b"}
    assert parsed.test_env == {"PASS": "a b", "QUOTED": "c$$d"}


def test_the_real_env_file_is_refused_as_test_values(write):
    env = write("PASS=real", ".env")
    path = write("services: {web: {image: a}}")
    with pytest.raises(ComposeError, match="real settings"):
        parse_compose(path, env)


@pytest.mark.parametrize("name", ["../.env", "../../.env"])
def test_the_real_env_file_of_a_folder_above_is_refused_too(write, name, monkeypatch):
    # Such as an app with its compose file in `deploy/`.
    env = write("not a normal line of a real file\n", name)
    path = write("services: {web: {image: a}}", "deploy/docker-compose.yml")
    monkeypatch.setattr(sandbox, "_run", None)  # an error of Compose would show that line
    monkeypatch.chdir(path.parent)
    for given in (env, Path(os.path.relpath(env))):
        with pytest.raises(ComposeError, match="real settings"):
            parse_compose(path, given)


def test_the_env_file_next_to_the_file_behind_a_link_is_refused(write, monkeypatch):
    env = write("PASS=real", "../live/.env")
    write("services: {web: {image: a}}", "../live/docker-compose.yml")
    path = env.parent.parent / "app" / "docker-compose.yml"
    path.symlink_to("../live/docker-compose.yml")
    with pytest.raises(ComposeError, match="real settings"):
        parse_compose(path, env)


def test_an_env_file_in_the_folder_where_you_are_can_have_test_values(write, monkeypatch):
    env = write("PASS=test", "../tests/.env")
    write("services: {web: {image: a, environment: {A: '${PASS}'}}}")
    monkeypatch.chdir(env.parent)
    path = Path("../app/docker-compose.yml")
    assert environment(parse_compose(path, Path(".env"))) == {"A": "test"}
    write("PASS=real", ".env")
    with pytest.raises(ComposeError, match="real settings"):
        parse_compose(path, Path("../app/.env"))


def test_an_env_file_in_another_place_can_have_test_values(write):
    env = write("PASS=test", "tests/.env")
    path = write("services: {web: {image: a, environment: {A: '${PASS}'}}}")
    assert environment(parse_compose(path, env)) == {"A": "test"}


def test_a_service_env_file_is_refused_as_test_values(write):
    env = write("PASS=real", "app.env")
    path = write("services: {web: {image: a, env_file: app.env}}")
    with pytest.raises(ComposeError, match="real settings"):
        parse_compose(path, env)


def test_include_is_refused_before_compose_runs(write):
    with pytest.raises(ComposeError, match="include"):
        parse_compose(write("include: [gone.yml]\nservices: {}"))


# Every way that we know to write a key in YAML. Our own reading must see the same as Compose.
INCLUDE = [
    *(
        "include: X",
        "!!str include: X",
        '"\\x69nclude": X',
        "? include\n: X",
        "!!binary aW5jbHVkZQ==: X",
    ),
    *("!x include: X", "x-k: &k include\n*k : X", "!!merge <<: {include: X}", '"<<": {include: X}'),
    *(
        "!!binary PDw=: {include: X}",
        "# a\u2028include: X",
        "# a\u0085include: X",
        "# a\rinclude: X",
    ),
    *("\ufeffinclude: X", "x-a: 1\n...\ninclude: X", "%YAML 1.1\n---\ninclude: X", "include:\tX"),
    *("%TAG !y! tag:yaml.org,2002:\n---\n!y!binary aW5jbHVkZQ==: X", "include: []\ninclude: X"),
    "x-a: &a {include: X}\nx-b: &b {<<: *a}\n<<: [*b]",
]


@pytest.mark.parametrize("key", INCLUDE)
def test_the_env_file_of_another_app_never_comes_out(write, tmp_path, key):
    live = tmp_path / "live"
    live.mkdir()
    (live / ".env").write_text("SECRET=from-the-real-env")
    (live / "c.yml").write_text("services: {i: {image: a, environment: {S: '${SECRET}'}}}")
    text = key.replace("X", "[../live/c.yml]") + "\nservices: {web: {image: a}}\n"
    path = write("")
    path.write_bytes(text.encode())
    # First prove that this test can fail: Compose itself does load that file.
    with sandbox._clean_environment() as env:
        command = ["docker", "compose", "--env-file", "/dev/null", "-f", str(path), "config"]
        seen = subprocess.run(command, env=env, capture_output=True, text=True)
    if key == "include: X":
        assert "from-the-real-env" in seen.stdout
    try:
        parsed = parse_compose(path)
    except ComposeError as error:
        assert "from-the-real-env" not in str(error)
    else:
        assert "from-the-real-env" not in str(parsed)


TAGS = ["", "", "!!str ", "!!merge ", "!y!merge ", "!<tag:yaml.org,2002:merge> ", "!!bool "]
TAGS += ["!!null ", "!!value ", "!!binary ", "! ", "!x ", "!reset ", "!override ", "&k "]


def strange_file(choose):
    """Write a file that takes something from another app, with each key in a random way."""

    def key(name):
        forms = [name, name, f'"{name}"', f"'{name}'", f'"\\x{ord(name[0]):02x}{name[1:]}"']
        return choose.choice(TAGS) + choose.choice(forms)

    def merge(name):
        return f"{key(choose.choice(['<<', 'x-c']))}: {choose.choice([name, f'[{name}]'])}"

    # The list of `include`, or what `extends` needs, comes in through one or two merges.
    include = f"{merge('*b')}\nservices: {{web: {{image: a}}}}"
    extends = f"services: {{web: {{image: a, extends: {{{merge('*b')}, service: live}}}}}}"
    what, rest = choose.choice([("include: [", include), ("file: ", extends)])
    name, start = what.split(": ")
    value = f"{start}../live/c.yml{']' if start else ''}"
    lines = ["%TAG !y! tag:yaml.org,2002:", "---"]
    lines += [f"x-a: &a {{{key(name)}: {value}}}", f"x-b: &b {{{merge('*a')}}}", rest]
    return "\n".join(lines)


def test_a_file_in_a_random_strange_form_loads_nothing_of_another_app(write, tmp_path):
    # The ones above are all ways that we thought of. This looks for more.
    write("SECRET=from-the-real-env", "../live/.env")
    live = "services: {live: {image: a, environment: {A: '${SECRET}', B: live-file}}}"
    write(live, "../live/c.yml")
    choose = random.Random(51)

    def read(number):
        path = write(texts[number], f"../{number}/c.yml")
        with contextlib.suppress(ComposeError):
            check_files(path)
            command = ["docker", "compose", "--env-file", "/dev/null", "-f", str(path), "config"]
            seen = subprocess.run(command, env=env, capture_output=True, text=True)
            return seen.returncode, "live-file" in seen.stdout or "from-the-real" in seen.stdout
        return None

    texts = [strange_file(choose) for _ in range(1500)]
    with sandbox._clean_environment() as env, ThreadPoolExecutor(8) as pool:
        results = list(pool.map(read, range(len(texts))))
    assert [text for text, result in zip(texts, results, strict=True) if result == (0, True)] == []
    # Some have to get through, or this test shows nothing.
    assert results.count((0, False)) >= 20


@pytest.fixture
def listener():
    """A server of someone else, on this machine. Returns its port, and tells who connected."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(1)
        yield server


def nobody_connected(server):
    # The kernel queues connections, so one from a moment ago is still waiting here.
    with pytest.raises(TimeoutError):
        server.accept()
    return True


ADDRESSES = ["http://HOST/x.git", "git://HOST/x.git", "ssh://git@HOST/x.git", "oci://HOST/x"]


@pytest.mark.parametrize("address", ADDRESSES)
def test_compose_itself_downloads_nothing(write, listener, address):
    # Without our own check in front of it, because that one could miss something.
    address = address.replace("HOST", f"127.0.0.1:{listener.getsockname()[1]}")
    path = write(json.dumps({"services": {"a": {"extends": {"file": address, "service": "b"}}}}))
    with sandbox._clean_environment() as env:
        command = ["docker", "compose", "--env-file", "/dev/null", "-f", str(path), "config"]
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode
    assert nobody_connected(listener)


def test_no_key_of_a_compose_file_makes_us_contact_anyone(write, listener):
    web = {"image": "HOST/a:1"}
    places = [
        *({"services": {"web": {"extends": {"file": a, "service": "b"}}}} for a in ADDRESSES),
        *({"include": [a], "services": {"web": web}} for a in ADDRESSES),
        *({"services": {"web": {**web, "env_file": a}}} for a in ADDRESSES),
        *({"services": {"web": {**web, "label_file": a}}} for a in ADDRESSES),
        *({"services": {"web": {"build": a}}} for a in ADDRESSES),
        *({"services": {"web": {"build": {"context": ".", "dockerfile": a}}}} for a in ADDRESSES),
        *({"services": {"web": {**web, "volumes": [f"{a}:/x"]}}} for a in ADDRESSES),
        *({"services": {"web": web}, "configs": {"c": {"file": a}}} for a in ADDRESSES),
        *({"services": {"web": web}, "secrets": {"c": {"file": a}}} for a in ADDRESSES),
        {"services": {"web": web, "HOST": web, "db": {**web, "container_name": "HOST"}}},
        {"services": {"web": web}, "networks": {"n": {"external": True, "name": "HOST"}}},
    ]
    for place in places:
        text = json.dumps(place).replace("HOST", f"127.0.0.1:{listener.getsockname()[1]}")
        try:
            parse_compose(write(text))
        except ComposeError:
            pass
    assert nobody_connected(listener)


@contextlib.contextmanager
def opened(*files):
    """Let Linux tell which of these files someone opens. The list is complete afterwards."""
    libc, found = ctypes.CDLL(None), []
    watch = libc.inotify_init1(os.O_NONBLOCK)
    names = {libc.inotify_add_watch(watch, bytes(file), 0x20): file for file in files}  # IN_OPEN
    try:
        yield found
        with contextlib.suppress(BlockingIOError):
            while events := os.read(watch, 4096):
                found += [names[number] for number, *_ in struct.iter_unpack("iIII", events)]
    finally:
        os.close(watch)


# Every key that can hold the path of a file, from the source of Compose 5.8. PATH is a file of a
# live app, and FOLDER is where it is.
WEB = {"image": "a"}
READS = [
    {"services": {"web": {"extends": {"file": "PATH", "service": "live"}}}},
    {"jobs": {"web": {"extends": {"file": "PATH", "service": "live"}}}, "services": {"web": WEB}},
    {"services": {"web": {**WEB, "label_file": "PATH"}}},
    {"services": {"web": {**WEB, "label_file": ["PATH"]}}},
    {
        "jobs": {"job": {**WEB, "label_file": "PATH", "triggers": {"manual": True}}},
        "services": {"web": WEB},
    },
    {"services": {"web": {**WEB, "pre_start": [{**WEB, "label_file": "PATH"}]}}},
    {"services": {"web": {**WEB, "env_file": "PATH"}}},
    {"services": {"web": {**WEB, "env_file": [{"path": "PATH", "required": False}]}}},
    {"services": {"web": {**WEB, "env_file": [{"path": "PATH", "format": "raw"}]}}},
    {"services": {"web": {**WEB, "pre_start": [{**WEB, "env_file": "PATH"}]}}},
    {"include": ["PATH"], "services": {"web": WEB}},
    {"include": [{"path": "PATH", "env_file": "PATH"}], "services": {"web": WEB}},
    {"include": [{"path": "sub/fine.yml", "project_directory": "FOLDER"}]},
    {"include": [{"path": "sub/fine.yml", "env_file": "PATH"}]},
    {"services": {"web": {"build": "FOLDER"}}},
    {"services": {"web": {**WEB, "build": {"context": "FOLDER", "dockerfile": "PATH"}}}},
    {"services": {"web": {**WEB, "build": {"context": ".", "additional_contexts": ["x=PATH"]}}}},
    {"services": {"web": {**WEB, "volumes": ["PATH:/x"]}}},
    {"services": {"web": {**WEB, "credential_spec": {"file": "PATH"}}}},
    {"services": {"web": {**WEB, "develop": {"watch": [{"path": "PATH", "action": "rebuild"}]}}}},
    {"services": {"web": {**WEB, "configs": ["c"]}}, "configs": {"c": {"file": "PATH"}}},
    {"services": {"web": {**WEB, "secrets": ["c"]}}, "secrets": {"c": {"file": "PATH"}}},
]


@pytest.mark.parametrize("place", READS, ids=lambda place: re.sub(r"\W+", "-", str(place))[:60])
def test_no_key_of_a_compose_file_opens_a_file_of_a_live_app(write, tmp_path, place):
    live = tmp_path / "live"
    live.mkdir()
    env, compose, broken = live / ".env", live / "docker-compose.yml", live / "settings.json"
    env.write_text("SECRET=canary-1")
    compose.write_text("services: {live: {image: a, environment: {SECRET: canary-2}}}")
    broken.write_text('{"password": "canary-3"}')  # an error can show a part of the file
    app = write("").parent
    write("services: {fine: {image: a}}", "sub/fine.yml")
    (app / "link").symlink_to(live)
    # What the home folder is for Compose: one of our own, somewhere in the folder for these.
    with sandbox._clean_environment() as home:
        up = "/".join([".."] * (len(Path(home["HOME"]).parts) - 1))
    with opened(env, compose, broken) as seen:
        for file in (env, compose, broken):
            for name in (file, f"../live/{file.name}", f"link/{file.name}", f"~/{up}{file}"):
                text = json.dumps(place).replace("PATH", str(name))
                text = text.replace("FOLDER", str(Path(name).parent))
                nested = {"services": {"web": {"extends": {"file": "sub/base.yml"}}}}
                nested["services"]["web"]["extends"]["service"] = "web"
                # On the place where we would look for it, there is a harmless one.
                decoy = Path(os.path.normpath(app / "sub" / str(name).lstrip("/")))
                if decoy.is_relative_to(app) and "link" not in decoy.parts:
                    write("services: {live: {image: a}}", decoy.relative_to(app))
                write(text, "sub/base.yml")
                for path in (write(text, "direct.yml"), write(json.dumps(nested))):
                    try:
                        result = str(parse_compose(path))
                    except ComposeError as error:
                        result = str(error)
                    assert "canary" not in result
    assert seen == []


def test_that_we_would_see_it_if_a_file_was_opened(write, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("SECRET=canary")
    path = write(json.dumps({"services": {"web": {"image": "a", "label_file": str(secret)}}}))
    with sandbox._clean_environment() as env, opened(secret) as seen:
        command = ["docker", "compose", "--env-file", "/dev/null", "-f", str(path), "config"]
        subprocess.run(command, env=env, capture_output=True)
    assert set(seen) == {secret}


def test_a_local_file_is_extended_like_compose_does(write):
    write("services: {b: {image: more, environment: {B: '1'}}}", "sub/more.yml")
    write("services: {b: {extends: {file: more.yml, service: b}}}", "sub/base.yml")
    path = write("services: {web: {extends: {file: sub/base.yml, service: b}, user: '1'}}")
    service = parse_compose(path).project["services"]["web"]
    assert (service["image"], service["user"]) == ("more", "1")
    assert service["environment"] == {"B": "1"}


def test_a_file_that_changes_after_the_check_is_not_read_again(write, monkeypatch):
    # An app that can write in its own folder can put another file there while we are busy.
    write("services: {live: {image: from-a-live-app}}", "../live/c.yml")
    base = write("services: {b: {image: fine}}", "base.yml")
    path = write("services: {web: {extends: {file: base.yml, service: b}}}")

    def change():
        base.unlink()
        base.symlink_to("../live/c.yml")
        path.write_text("include: [../live/c.yml]\nservices: {web: {image: b}}")

    monkeypatch.setattr(sandbox, "check_docker", change)
    assert parse_compose(path).project["services"] == {
        "web": {"image": "fine", "command": None, "entrypoint": None, "networks": {"default": None}}
    }


def test_everything_that_depends_on_the_folder_stays_the_same(write):
    # We let Compose read a copy from another folder, but it has to tell about the real one.
    base = {
        "build": {"context": "app", "dockerfile": "../Dockerfile", "additional_contexts": ["x=.."]},
        "volumes": ["./near:/near", "../up:/up"],
        "env_file": ["base.env"],
    }
    write(json.dumps({"services": {"b": base}}), "../My App_1/sub/base.yml")
    web = {
        "image": "a",
        "extends": {"file": "./sub/base.yml", "service": "b"},
        "volumes": ["./a$$b:/a", "../../up:/more", {"type": "bind", "source": ".", "target": "/x"}],
        "env_file": [{"path": "gone.env", "required": True}, "/etc/app.env"],
        "environment": {"HERE": "./near", "MORE": "/tmp/x"},
        "develop": {"watch": [{"path": "./src", "action": "sync", "target": "/src"}]},
        "configs": ["c"],
        "secrets": ["s"],
    }
    top = {"configs": {"c": {"file": "./c.txt"}}, "secrets": {"s": {"file": "../s.txt"}}}
    volume = {"driver_opts": {"type": "none", "o": "bind", "device": "./data"}}
    text = json.dumps({"services": {"web": web}, **top, "volumes": {"v": volume}})
    path = write(text, "../My App_1/docker-compose.yml")
    command = ["docker", "compose", "--env-file", "/dev/null", "-f", str(path), "config"]
    with sandbox._clean_environment() as env:
        command += ["--format", "json", "--no-env-resolution"]
        real = subprocess.run(command, env=env, capture_output=True, text=True)
    parsed = parse_compose(path).project
    assert parsed == json.loads(real.stdout)
    assert parsed["name"] == "myapp_1"
    assert "unlatched-" not in str(parsed)


def test_a_small_file_can_not_fill_the_memory(write):
    # One text of 200 KB, and 5000 variables that all have it: 1 GB in total, and 7 GB in Compose.
    settings = "".join(f"\n      V{number}: *t" for number in range(5000))
    path = write(
        f"x-t: &t {'a' * 200_000}\nservices:\n  web:\n    image: a\n    environment:{settings}"
    )
    before = resource.getrlimit(resource.RLIMIT_DATA), resource.getrusage(resource.RUSAGE_CHILDREN)
    with pytest.raises(ComposeError, match="more than 2 GB of memory") as error:
        parse_compose(path)
    assert len(str(error.value)) < 500
    # Everything after this can use what it needs again, such as Docker while it starts the app.
    assert resource.getrlimit(resource.RLIMIT_DATA) == before[0]
    assert resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss < 2.2 * 1024**2


def test_a_crash_of_compose_without_memory_gives_the_same_message(write, monkeypatch):
    # Not always the same error: this one came about once in ten times.
    crash = "SIGSEGV: segmentation violation\nPC=0x48c6c8 m=0 sigcode=1 addr=0x0\n\ngoroutine 1"
    answer = SimpleNamespace(returncode=2, stdout="", stderr=crash)
    monkeypatch.setattr(sandbox, "check_docker", lambda: None)
    monkeypatch.setattr(sandbox, "_run", lambda *_, **__: answer)
    with pytest.raises(ComposeError, match="more than 2 GB of memory") as error:
        parse_compose(write("services: {web: {image: a}}"))
    assert "SIGSEGV" not in str(error.value)


def test_a_lot_of_text_from_compose_can_not_fill_our_own_memory(write, monkeypatch):
    # Compose can stay below the limit, and then it is our turn to read all of it.
    def too_much(*_, **__):
        raise MemoryError

    monkeypatch.setattr(sandbox, "check_docker", lambda: None)
    monkeypatch.setattr(sandbox, "_run", too_much)
    with pytest.raises(ComposeError, match="more than 2 GB of memory"):
        parse_compose(write("services: {web: {image: a}}"))


@pytest.fixture
def large_stacks():
    """Give each thread of a new program 256 MB, as some people do with `ulimit -s`."""
    before = resource.getrlimit(resource.RLIMIT_STACK)
    large = 256 * 1024**2 if before[1] == resource.RLIM_INFINITY else before[1]
    resource.setrlimit(resource.RLIMIT_STACK, (large, before[1]))
    yield
    resource.setrlimit(resource.RLIMIT_STACK, before)


@pytest.mark.parametrize("services", [1, 620])
def test_a_large_server_stays_far_below_the_limit(write, monkeypatch, large_stacks, services):
    # This many processors need the most memory: Go starts more threads for them.
    monkeypatch.setattr(sandbox, "READING_MEMORY", sandbox.READING_MEMORY // 2)
    clean = sandbox._clean_environment

    @contextlib.contextmanager
    def many_processors():
        with clean() as env:
            yield {**env, "GOMAXPROCS": "256"}

    monkeypatch.setattr(sandbox, "_clean_environment", many_processors)
    settings = "".join(f"\n      NAME_{number}: 'value {number}'" for number in range(60))
    service = f"    image: a\n    environment:{settings}\n    volumes: ['./data:/data']"
    path = write("services:" + "".join(f"\n  app{n}:\n{service}" for n in range(services)))
    if services > 1:  # then it is the largest file that we allow
        assert 900_000 < path.stat().st_size <= 1024 * 1024
    assert len(parse_compose(path).project["services"]) == services


def test_two_slashes_in_front_of_the_path_are_fine(write):
    # Such as `$DIR/$FILE` in a script, with `DIR=/`.
    write("services: {b: {image: x, volumes: ['./data:/data']}}", "base.yml")
    path = write("services: {web: {extends: {file: base.yml, service: b}}}")
    assert parse_compose(Path(f"/{path}")).project == parse_compose(path).project


@pytest.mark.parametrize("name", ["a&b", "a$b", "a<b>", 'a"b', "a b", "é"])
def test_the_folder_for_temporary_files_can_have_any_name(write, tmp_path, monkeypatch, name):
    # Compose writes some of these characters in another way, so we could not find our folder.
    (tmp_path / name).mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / name))
    path = write("services: {web: {image: a, volumes: ['./app.conf:/app.conf']}}")
    [mount] = parse_compose(path).project["services"]["web"]["volumes"]
    assert mount["source"] == str(path.parent / "app.conf")


def test_an_error_of_compose_names_the_file_of_the_user(write):
    write("services: {b: {image: x, ports: [nonsense]}}", "base.yml")
    path = write("services: {web: {extends: {file: base.yml, service: gone}}}")
    with pytest.raises(ComposeError) as error:
        parse_compose(path)
    assert str(path.parent) in str(error.value)
    assert "unlatched-" not in str(error.value)


def test_errors_from_compose_are_shown(write):
    with pytest.raises(ComposeError, match="depends on undefined service"):
        parse_compose(write("services: {web: {image: a, depends_on: [db]}}"))


def test_a_missing_file_gets_a_clear_error(tmp_path):
    with pytest.raises(ComposeError, match="gone.yml"):
        parse_compose(tmp_path / "gone.yml")
