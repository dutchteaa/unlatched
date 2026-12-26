"""Which servers the app tries to contact: the DNS server, and what we make of its notes."""

import json
import struct

import pytest

from unlatched.lookups import MAX_NAMES, Notes, read_question, refuse
from unlatched.record import MORE_NAMES, load_lookups, server_names

RUN = "0123456789ab"


def question(name, number=7):
    labels = b"".join(bytes([len(part)]) + part.encode() for part in name.split("."))
    header = struct.pack(">HHHHHH", number, 0x0100, 1, 0, 0, 0)
    return header + labels + b"\0" + struct.pack(">HH", 1, 1)


# --- The DNS server ---------------------------------------------------------


def test_the_name_in_a_question_is_read():
    packet = question("updates.example.com")
    assert read_question(packet) == ("updates.example.com", packet[12:])


@pytest.mark.parametrize(
    "packet", [b"", b"short", question("a.example.com")[:20], question("a.example.com")[:-3]]
)
def test_a_broken_question_is_not_answered(packet):
    # The app can send anything here, and that must not stop the server.
    assert read_question(packet) is None


def test_every_name_does_not_exist():
    packet = question("updates.example.com", number=4242)
    answer = refuse(packet, packet[12:])
    number, flags, questions, answers, *_ = struct.unpack(">HHHHHH", answer[:12])
    assert number == 4242
    assert flags & 0x8000  # this is an answer
    assert flags & 0xF == 3  # and it says: no such name
    assert (questions, answers) == (1, 0)
    assert answer[12:] == packet[12:]


def test_a_name_is_written_down_once_for_each_container(tmp_path):
    asked = []

    def who(address):
        asked.append(address)
        return f"container at {address}"

    with (tmp_path / "notes").open("w") as file:
        notes = Notes(file, who)
        for address in ("10.0.0.2", "10.0.0.2", "10.0.0.3"):
            notes.add("a.example.com", address)
    lines = [json.loads(line) for line in (tmp_path / "notes").read_text().splitlines()]
    assert [line["who"] for line in lines] == ["container at 10.0.0.2", "container at 10.0.0.3"]
    assert len(asked) == 2


def test_an_app_can_not_fill_the_disk(tmp_path):
    with (tmp_path / "notes").open("w") as file:
        notes = Notes(file, str)
        for number in range(MAX_NAMES + 50):
            notes.add(f"{number}.example.com", "10.0.0.2")
    assert len((tmp_path / "notes").read_text().splitlines()) == MAX_NAMES


def test_a_list_that_is_full_says_so(tmp_path):
    # An app could look up many made-up names first, to hide the real one.
    path = tmp_path / "notes"
    for count, full in ((MAX_NAMES - 1, False), (MAX_NAMES + 50, True)):
        with path.open("w") as file:
            notes = Notes(file, str)
            for number in range(count):
                notes.add(f"{number}.example.org", "10.0.0.2")
        found = load_lookups(path, RUN, own_names=set())
        assert len(found["another container"]) == MAX_NAMES - 1
        assert (MORE_NAMES in found) == full


# --- Reading its notes ------------------------------------------------------


def load(tmp_path, *entries, own=()):
    path = tmp_path / "lookups.jsonl"
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return load_lookups(path, RUN, own_names=set(own))


def entry(name, service="web"):
    return {"name": name, "who": f"unlatched-{RUN}-{service}-1.unlatched-{RUN}_app"}


def test_names_are_grouped_by_service(tmp_path):
    found = load(
        tmp_path,
        entry("updates.example.org"),
        entry("mail.example.org", "my-worker"),
        entry("Telemetry.Example.org."),
        entry("telemetry.example.org"),
    )
    assert found == {
        "web": ["telemetry.example.org", "updates.example.org"],
        "my-worker": ["mail.example.org"],
    }


@pytest.mark.parametrize(
    "name",
    [
        "db",  # without a dot it can only be another container
        "my.cache",
        "2.0.18.172.in-addr.arpa",
        "1.0.0.0.ip6.arpa",
        "example.com",  # the automatic browser types this in forms itself
        "",
    ],
)
def test_names_that_are_not_another_server_are_left_out(tmp_path, name):
    assert load(tmp_path, entry(name), own=["my.cache"]) == {}


def test_the_questions_of_our_own_containers_are_left_out(tmp_path):
    ours = [entry("live.example.org", name) for name in ("unlatched-proxy", "unlatched-dns")]
    assert load(tmp_path, *ours, entry("a.example.org")) == {"web": ["a.example.org"]}


def test_the_questions_of_the_automatic_browser_are_left_out(tmp_path):
    # The report has another line for what the pages load.
    browser = {"name": "cdn.example.org", "who": f"unlatched-{RUN}-browser.unlatched-{RUN}_app"}
    # A service of the app can have the same name.
    assert load(tmp_path, browser, entry("a.example.org", "browser")) == {
        "browser": ["a.example.org"]
    }


def test_an_unknown_container_is_not_hidden(tmp_path):
    found = load(tmp_path, {"name": "a.example.org", "who": "172.18.0.9"})
    assert found == {"another container": ["a.example.org"]}


def test_a_half_written_line_is_left_for_later(tmp_path):
    path = tmp_path / "lookups.jsonl"
    path.write_text(json.dumps(entry("a.example.org")) + '\n{"name": "b.exa')
    assert load_lookups(path, RUN, own_names=set()) == {"web": ["a.example.org"]}


def test_strange_names_can_not_change_the_report():
    names = ["a`b.example.org", "x\x1b[31m.example.org", "<b>.example.org", "fine.example.org"]
    assert server_names(names) == [
        "?b?.example.org",
        "a?b.example.org",
        "fine.example.org",
        "x??31m.example.org",
    ]
