"""Reading the user's compose file without touching their real settings."""

import json
import socket
import subprocess

import pytest

from unlatched import sandbox
from unlatched.compose import ComposeError
from unlatched.sandbox import parse_compose

pytestmark = pytest.mark.docker


@pytest.fixture
def write(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()

    def _write(text, name="docker-compose.yml"):
        path = folder / name
        path.parent.mkdir(exist_ok=True)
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
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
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


def test_a_local_file_is_extended_like_compose_does(write):
    write("services: {b: {image: more, environment: {B: '1'}}}", "sub/more.yml")
    write("services: {b: {extends: {file: more.yml, service: b}}}", "sub/base.yml")
    path = write("services: {web: {extends: {file: sub/base.yml, service: b}, user: '1'}}")
    service = parse_compose(path).project["services"]["web"]
    assert (service["image"], service["user"]) == ("more", "1")
    assert service["environment"] == {"B": "1"}


def test_errors_from_compose_are_shown(write):
    with pytest.raises(ComposeError, match="depends on undefined service"):
        parse_compose(write("services: {web: {image: a, depends_on: [db]}}"))


def test_a_missing_file_gets_a_clear_error(tmp_path):
    with pytest.raises(ComposeError, match="gone.yml"):
        parse_compose(tmp_path / "gone.yml")
