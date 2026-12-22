"""The redirect rule. The rest of the addon is tested inside the real proxy in test_start.py."""

import zlib

import pytest

from unlatched.addon import Scanner, canary_png, leads_away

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


# --- Canary -----------------------------------------------------------------

CANARY = "unlatched-0a1b2c3d"


@pytest.mark.parametrize(
    "chunks",
    [
        [b"a unlatched-0a1b2c3d b"],
        [b"a unlatched-0a", b"1b2c3d b"],
        [bytes([byte]) for byte in b"xx unlatched-0a1b2c3d"],
    ],
)
def test_the_canary_is_found_across_chunks(chunks):
    scanner = Scanner(CANARY)
    assert sum(scanner.found_in(chunk) for chunk in chunks) == 1
    assert scanner.size == sum(map(len, chunks))


def test_the_canary_is_reported_once():
    scanner = Scanner(CANARY)
    assert [scanner.found_in(CANARY.encode()) for _ in range(2)] == [True, False]


def test_a_part_of_the_canary_is_not_enough():
    scanner = Scanner(CANARY)
    assert not any(scanner.found_in(c) for c in (b"unlatched-", b"x", b"0a1b2c3d", b""))


def test_the_canary_image_is_a_valid_png_with_the_text_inside():
    data = canary_png(CANARY)
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert CANARY.encode() in data
    # Walk through the parts the way an image reader does, and check each checksum.
    position, parts = 8, {}
    while position < len(data):
        length = int.from_bytes(data[position : position + 4])
        kind = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        assert int.from_bytes(data[position + 8 + length :][:4]) == zlib.crc32(kind + body)
        parts[kind] = body
        position += length + 12
    width, height = int.from_bytes(parts[b"IHDR"][:4]), int.from_bytes(parts[b"IHDR"][4:8])
    # Every row has one byte for the filter and three per pixel.
    assert len(zlib.decompress(parts[b"IDAT"])) == height * (1 + 3 * width)
    assert list(parts)[-1] == b"IEND"
