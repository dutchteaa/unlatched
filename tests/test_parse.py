"""Reading the user's compose file without touching their real settings."""

import pytest

from unlatched.compose import ComposeError
from unlatched.sandbox import parse_compose

pytestmark = pytest.mark.docker


@pytest.fixture
def write(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()

    def _write(text, name="docker-compose.yml"):
        path = folder / name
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


def test_errors_from_compose_are_shown(write):
    with pytest.raises(ComposeError, match="depends on undefined service"):
        parse_compose(write("services: {web: {image: a, depends_on: [db]}}"))


def test_a_missing_file_gets_a_clear_error(tmp_path):
    with pytest.raises(ComposeError, match="gone.yml"):
        parse_compose(tmp_path / "gone.yml")
