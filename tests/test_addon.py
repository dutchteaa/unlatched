"""The redirect rule. The rest of the addon is tested inside the real proxy in test_start.py."""

import pytest

from unlatched.addon import leads_away

HOST = "127.0.0.1:4000"


@pytest.mark.parametrize(
    "location",
    [
        "/login",
        "login?next=//evil.example.com",
        "?page=2",
        "#top",
        "",
        "http://127.0.0.1:4000/login",
        "HTTP://127.0.0.1:4000",
        "https://127.0.0.1:4000/login",
        "//127.0.0.1:4000/login",
    ],
)
def test_redirects_inside_the_sandbox_are_allowed(location):
    assert not leads_away(location, HOST)


@pytest.mark.parametrize(
    "location",
    [
        "https://live.example.com/login",
        "//live.example.com/login",
        # The same machine on another port can be the live app.
        "http://127.0.0.1/login",
        "http://127.0.0.1:8080/login",
        "http://127.0.0.1:4000@live.example.com/",
        "http://127.0.0.1:4000.example.com/",
        # Browsers read all of these as another host too.
        "/\\live.example.com",
        "\\\\live.example.com",
        " //live.example.com",
        "/\t/live.example.com",
        "https:live.example.com",
        "https:/live.example.com",
        "http:///live.example.com",
        "myapp://login",
        "http://[broken",
    ],
)
def test_redirects_to_another_host_are_blocked(location):
    assert leads_away(location, HOST)
