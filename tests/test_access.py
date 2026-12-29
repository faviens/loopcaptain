"""Who the board answers: only a browser that opened the address `serve` printed."""

from __future__ import annotations

import hmac
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from loopcaptain.board.access import Session, is_open, local_path
from loopcaptain.board.app import board_hosts, create_app, entry_address, named_sessions_for, session_for
from loopcaptain.board.discover import Config
from loopcaptain.board.steer import Runner
from loopcaptain.protocol import store

HOST = "board.test"
PARTS = {"repo_key": "some-repo", "loop_id": "scan"}


@pytest.fixture
def stranger(scan: Path, tmp_path: Path) -> TestClient:
    """A client that never opened the printed address."""
    (scan / "notes.md").write_text("# Plan\n")
    app = create_app(
        config=lambda: Config(repos=(scan,)),
        runner=Runner(tmp_path / "state"),
        allowed_hosts=frozenset({HOST}),
    )
    return TestClient(app, base_url=f"http://{HOST}", follow_redirects=False)


def session_of(client: TestClient) -> Session:
    session: Session = client.app.state.session  # type: ignore[attr-defined]
    return session


def routes_of(client: TestClient) -> list[tuple[str, str]]:
    """Every method and address the app routes, the entry excepted."""
    found: list[tuple[str, str]] = []
    for route in client.app.routes:  # type: ignore[attr-defined]
        if isinstance(route, APIRoute) and route.name != "enter":
            path = re.sub(r"\{(\w+)\}", lambda match: PARTS[match.group(1)], route.path)
            found.extend((method, path) for method in sorted(route.methods or ()))
    return found


def test_every_route_refuses_a_browser_that_was_not_let_in(stranger: TestClient, scan: Path) -> None:
    token = stranger.app.state.token  # type: ignore[attr-defined]
    routes = routes_of(stranger)

    for method, path in routes:
        answer = stranger.request(
            method, path, params={"path": "notes.md"}, data={"token": token, "text": "hello"}
        )

        assert answer.status_code == 401, (method, path)
        assert "Open the board from its own address" in answer.text, (method, path)
        assert "Market scan" not in answer.text and "Plan" not in answer.text
    assert {path for _, path in routes} >= {
        "/",
        "/pulse",
        "/connect",
        "/connect/LOOPS.md",
        "/loop/some-repo/scan",
        "/loop/some-repo/scan/pulse",
        "/loop/some-repo/scan/file",
        "/loop/some-repo/scan/reply",
        "/loop/some-repo/scan/stop",
        "/loop/some-repo/scan/pause",
        "/loop/some-repo/scan/resume",
        "/loop/some-repo/scan/start",
        "/loop/some-repo/scan/kill",
    }
    assert store.read_inbox(scan, "scan") == ([], [])


def test_an_address_that_is_no_route_is_refused_the_same_way(stranger: TestClient) -> None:
    assert stranger.get("/nothing/here").status_code == 401
    assert stranger.post("/enter", data={"key": session_of(stranger).key}).status_code == 405


@pytest.mark.parametrize(
    "path", ["/enterx", "/enter/", "/enter/x", "/entered", "/static", "/staticx/board.css", "/staticx/../"]
)
def test_an_address_that_only_begins_like_an_open_one_is_refused(stranger: TestClient, path: str) -> None:
    assert not is_open(path)
    assert stranger.get(path).status_code == 401


def test_the_stylesheet_and_the_script_are_open_so_the_refusal_can_be_drawn(stranger: TestClient) -> None:
    assert stranger.get("/static/style.css").status_code == 200
    assert stranger.get("/static/board.js").status_code == 200


def test_the_printed_address_lets_the_browser_in_and_leads_to_the_clean_address(
    stranger: TestClient,
) -> None:
    entered = stranger.get(session_of(stranger).entry_path)

    cookie = entered.headers["set-cookie"].lower()
    assert entered.status_code == 303 and entered.headers["location"] == "/"
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "max-age" not in cookie and "expires" not in cookie
    assert stranger.get("/").status_code == 200
    assert "Market scan" in stranger.get("/loop/some-repo/scan").text


def test_the_entry_may_lead_on_to_a_page_of_the_board_and_nowhere_else(stranger: TestClient) -> None:
    path = session_of(stranger).entry_path

    assert stranger.get(f"{path}&next=/connect").headers["location"] == "/connect"
    assert stranger.get(f"{path}&next=//other.example/").headers["location"] == "/"
    assert stranger.get(f"{path}&next=https://other.example/").headers["location"] == "/"
    assert (
        local_path("/\\other.example") == "/" and local_path("/loop/a/b?tab=rounds") == "/loop/a/b?tab=rounds"
    )


@pytest.mark.parametrize("key", ["", "guess", "ü"])
def test_a_wrong_key_lets_nobody_in(stranger: TestClient, key: str) -> None:
    refused = stranger.get("/enter", params={"key": key})

    assert refused.status_code == 401 and "set-cookie" not in refused.headers
    assert stranger.get("/").status_code == 401


def test_a_cookie_from_an_earlier_start_is_refused(stranger: TestClient) -> None:
    earlier = Session()
    stranger.cookies.set(earlier.cookie_name, earlier.issue() or "")

    refused = stranger.get("/")

    assert refused.status_code == 401 and "new key" in refused.text


def test_the_key_is_not_the_cookie_and_appears_on_no_page(stranger: TestClient) -> None:
    session = session_of(stranger)
    refusal = stranger.get("/").text
    stranger.get(session.entry_path)
    pages = [
        stranger.request(method, path, params={"path": "notes.md"}) for method, path in routes_of(stranger)
    ]

    cookie = session.cookie or ""
    assert (
        cookie and session.key != cookie and session.key not in repr(session) and cookie not in repr(session)
    )
    for page in [*pages, stranger.get("/static/board.js")]:
        assert session.key not in page.text and cookie not in page.text
        assert session.key not in str(page.headers)
    assert session.key not in refusal


def test_the_refusal_carries_the_same_headers_as_every_page(stranger: TestClient) -> None:
    refused = stranger.get("/")

    assert "default-src 'self'" in refused.headers["content-security-policy"]
    assert refused.headers["cache-control"] == "no-store"
    assert not re.search(r"<script(?![^>]*\bsrc=)", refused.text) and " style=" not in refused.text


def test_a_request_for_another_host_is_refused_before_the_key_is_looked_at(stranger: TestClient) -> None:
    entered = stranger.get(session_of(stranger).entry_path, headers={"host": "other.example"})

    assert entered.status_code == 400 and "set-cookie" not in entered.headers


def test_two_boards_on_one_machine_keep_their_cookies_apart() -> None:
    first, second = session_for(8484), session_for(8485)

    assert first.cookie_name != second.cookie_name and first.key != second.key
    assert entry_address(8484, first) == f"http://127.0.0.1:8484/enter?key={first.key}"
    assert not second.admits({first.cookie_name: first.issue() or ""})


def test_the_security_text_says_another_server_on_the_address_gets_the_cookie() -> None:
    text = " ".join((Path(__file__).resolve().parents[1] / "SECURITY.md").read_text(encoding="utf-8").split())

    assert "another web server on `127.0.0.1` that you open in the same browser receives" in text
    assert "changes at each start" in text


def test_the_printed_address_lets_one_browser_in_and_no_second(stranger: TestClient) -> None:
    path = session_of(stranger).entry_path
    first = stranger.get(path)
    second_browser = TestClient(stranger.app, base_url=f"http://{HOST}", follow_redirects=False)

    refused = second_browser.get(path)

    assert first.status_code == 303
    assert refused.status_code == 401 and "set-cookie" not in refused.headers
    assert "works once" in refused.text and "loopcaptain serve" in refused.text
    assert second_browser.get("/").status_code == 401


def test_the_browser_let_in_may_open_the_address_again(stranger: TestClient) -> None:
    path = session_of(stranger).entry_path
    stranger.get(path)

    again = stranger.get(f"{path}&next=/connect")

    assert again.status_code == 303 and again.headers["location"] == "/connect"


def test_the_key_alone_cannot_make_the_cookie(stranger: TestClient) -> None:
    """The cookie is issued at the first use of the address, not derived from it: a copy of the
    address, even one never opened, does not let a second browser in by setting a cookie by hand."""
    session = session_of(stranger)
    derived = hmac.new(session.key.encode(), b"loopcaptain session cookie", "sha256").hexdigest()
    stranger.cookies.set(session.cookie_name, derived)

    assert stranger.get("/").status_code == 401


# ---- a named host: a second device behind a proxy on this machine ----

NAMED = "box.tail1234.ts.net"


@pytest.fixture
def two_doors(scan: Path, tmp_path: Path) -> tuple[TestClient, TestClient]:
    """A laptop's browser on the board's own address and a phone's on a named host, neither let in."""
    doors = named_sessions_for(8484, [NAMED])
    app = create_app(
        config=lambda: Config(repos=(scan,)),
        runner=Runner(tmp_path / "state"),
        allowed_hosts=board_hosts(8484, [NAMED]),
        session=session_for(8484),
        named_sessions=doors,
    )
    laptop = TestClient(app, base_url="http://127.0.0.1:8484", follow_redirects=False)
    phone = TestClient(app, base_url=f"https://{NAMED}", follow_redirects=False)
    return laptop, phone


def named_session_of(client: TestClient) -> Session:
    session: Session = client.app.state.named_sessions[NAMED]  # type: ignore[attr-defined]
    return session


def test_the_laptop_and_a_named_host_are_each_let_in_by_an_address_of_their_own(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    laptop, phone = two_doors
    own, named = session_of(laptop), named_session_of(phone)

    assert own.key != named.key
    assert laptop.get(own.entry_path).status_code == 303
    assert phone.get(named.entry_path).status_code == 303
    assert laptop.get("/").status_code == 200 and phone.get("/").status_code == 200
    assert own.cookie != named.cookie


def test_the_named_hosts_address_is_spent_without_spending_the_laptops(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    laptop, phone = two_doors
    named = named_session_of(phone)
    phone.get(named.entry_path)
    second_phone = TestClient(phone.app, base_url=f"https://{NAMED}", follow_redirects=False)

    refused = second_phone.get(named.entry_path)

    assert refused.status_code == 401 and "works once" in refused.text
    assert "set-cookie" not in refused.headers
    assert laptop.get(session_of(laptop).entry_path).status_code == 303
    assert laptop.get("/").status_code == 200


def test_the_used_page_on_a_named_host_says_how_to_restart_with_that_name(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    """A restart without `--host-name` would refuse the phone's name altogether."""
    laptop, phone = two_doors
    own, named = session_of(laptop), named_session_of(phone)
    phone.get(named.entry_path)
    laptop.get(own.entry_path)
    second_phone = TestClient(phone.app, base_url=f"https://{NAMED}", follow_redirects=False)
    second_laptop = TestClient(phone.app, base_url="http://127.0.0.1:8484", follow_redirects=False)

    on_phone = second_phone.get(named.entry_path).text
    on_laptop = second_laptop.get(own.entry_path).text

    assert f"<code>loopcaptain serve --host-name {NAMED}</code>" in on_phone
    assert "make serve" not in on_phone
    assert "<code>loopcaptain serve</code> (or <code>make serve</code>)" in on_laptop
    assert "--host-name" not in on_laptop


def test_the_key_of_one_host_does_not_open_the_other(two_doors: tuple[TestClient, TestClient]) -> None:
    laptop, phone = two_doors

    on_phone = phone.get(session_of(laptop).entry_path)
    on_laptop = laptop.get(named_session_of(phone).entry_path)

    assert on_phone.status_code == 401 and "set-cookie" not in on_phone.headers
    assert on_laptop.status_code == 401 and "set-cookie" not in on_laptop.headers
    assert not session_of(laptop).spent and not named_session_of(phone).spent


def test_the_cookie_of_one_host_is_refused_on_the_other(two_doors: tuple[TestClient, TestClient]) -> None:
    laptop, phone = two_doors
    own, named = session_of(laptop), named_session_of(phone)
    laptop.get(own.entry_path)
    phone.get(named.entry_path)
    carried_to_phone = TestClient(phone.app, base_url=f"https://{NAMED}", follow_redirects=False)
    carried_to_laptop = TestClient(phone.app, base_url="http://localhost:8484", follow_redirects=False)

    on_phone = carried_to_phone.get("/", headers={"cookie": f"{named.cookie_name}={own.cookie}"})
    on_laptop = carried_to_laptop.get("/", headers={"cookie": f"{own.cookie_name}={named.cookie}"})

    assert own.cookie_name == named.cookie_name
    assert on_phone.status_code == 401 and on_laptop.status_code == 401
    assert (
        carried_to_laptop.get("/", headers={"cookie": f"{own.cookie_name}={own.cookie}"}).status_code == 200
    )


def test_the_named_hosts_cookie_is_for_https_only_and_the_laptops_is_as_before(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    laptop, phone = two_doors

    named = phone.get(named_session_of(phone).entry_path).headers["set-cookie"].lower()
    own = laptop.get(session_of(laptop).entry_path).headers["set-cookie"].lower()

    assert "; secure" in named and "httponly" in named and "samesite=strict" in named
    assert "secure" not in own and "httponly" in own and "samesite=strict" in own


def test_a_host_that_is_neither_is_refused_on_a_board_with_a_named_host(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    laptop, phone = two_doors
    laptop.get(session_of(laptop).entry_path)

    for host in ("other.example", f"{NAMED}:8484", f"evil.{NAMED}", "127.0.0.1:9999", ""):
        refused = laptop.get("/", headers={"host": host})
        entered = phone.get(named_session_of(phone).entry_path, headers={"host": host})

        assert refused.status_code == 400, host
        assert entered.status_code == 400 and "set-cookie" not in entered.headers, host
    assert not named_session_of(phone).spent


def test_the_locked_page_on_a_named_host_points_at_the_line_for_that_name(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    laptop, phone = two_doors

    assert f"the line that names <code>{NAMED}</code>" in phone.get("/").text
    assert NAMED not in laptop.get("/").text


def test_a_named_host_gets_https_addresses_when_the_proxy_does_not_say_the_scheme(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    """The board hears plain HTTP from the proxy; a proxy that keeps Host may send no X-Forwarded-Proto."""
    laptop, phone = two_doors
    named = named_session_of(phone)
    phone.get(named.entry_path)
    behind_proxy = TestClient(phone.app, base_url=f"http://{NAMED}", follow_redirects=False)

    locked = behind_proxy.get("/").text
    page = behind_proxy.get("/", headers={"cookie": f"{named.cookie_name}={named.cookie}"})
    laptop.get(session_of(laptop).entry_path)

    assert f'href="https://{NAMED}/static/style.css' in locked and f"http://{NAMED}" not in locked
    assert page.status_code == 200
    assert f'href="https://{NAMED}/static/style.css' in page.text and f"http://{NAMED}" not in page.text
    assert 'href="http://127.0.0.1:8484/static/style.css' in laptop.get("/").text


def test_the_foot_of_a_page_on_a_named_host_does_not_say_only_this_machine(
    two_doors: tuple[TestClient, TestClient],
) -> None:
    """Under a named host the page is on another device: the foot says by which name it got there."""
    laptop, phone = two_doors
    locked_phone, locked_laptop = phone.get("/").text, laptop.get("/").text
    phone.get(named_session_of(phone).entry_path)
    laptop.get(session_of(laptop).entry_path)
    html = {"accept": "text/html"}
    reached = f"Answers on its own machine and, through a proxy there, as <code>{NAMED}</code>"

    for page in (locked_phone, phone.get("/").text, phone.get("/loop/no/such", headers=html).text):
        assert reached in page and "only on this machine" not in page
    assert f"{reached}, and only to a browser that opened its address." in locked_phone
    assert "Answers only on this machine, and only to a browser that opened its address." in locked_laptop
    for page in (laptop.get("/").text, laptop.get("/loop/no/such", headers=html).text):
        assert "request. Answers only on this machine. <button" in page and NAMED not in page


def test_the_security_text_says_what_a_device_on_a_named_host_can_do() -> None:
    text = " ".join((Path(__file__).resolve().parents[1] / "SECURITY.md").read_text(encoding="utf-8").split())

    assert "press Start, which runs the loop's declared start command on the laptop" in text
    assert "Never expose it publicly (`tailscale funnel`" in text
    assert "The key and the cookie of one host are refused on the other" in text


def test_no_text_says_nothing_leaves_the_machine_without_naming_the_devices_let_in() -> None:
    root = Path(__file__).resolve().parents[1]
    security, faq, agents, llms = (
        " ".join((root / name).read_text(encoding="utf-8").split())
        for name in ("SECURITY.md", "docs/faq.md", "AGENTS.md", "docs/llms.txt")
    )

    assert "Nothing is sent off the machine." not in security
    assert "go to the devices let in under `--host-name`, through that proxy, and nowhere else" in security
    assert "sends nothing anywhere. It reads" not in faq
    assert "Started with `--host-name`, it also answers a device of yours" in faq
    assert "sends nothing anywhere, except the pages to a device let in under `serve --host-name`" in agents
    assert "nothing leaves the machine except to the devices the person lets in" in llms


def test_the_texts_say_an_address_never_opened_stays_valid_until_the_board_stops() -> None:
    root = Path(__file__).resolve().parents[1]
    security, architecture = (
        " ".join((root / name).read_text(encoding="utf-8").split())
        for name in ("SECURITY.md", "docs/ARCHITECTURE.md")
    )

    assert "refused after that, so a copy left in a history" not in security
    assert "Once it has been opened, a copy left in a history, a scrollback or a transcript lets" in security
    assert "An address that was never opened stays valid until that board stops" in security
    assert (
        "An entry address that is printed and never opened stays valid until the board stops" in architecture
    )
