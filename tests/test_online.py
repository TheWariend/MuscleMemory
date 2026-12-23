"""Saving skills to an account: opt-in, skills only, and never in the way of local memory."""

import json
import stat

import httpx
import pytest
from conftest import evaluate, learned
from musclememory import local, online
from musclememory.config import Settings

SECRET_REQUEST = "Inspect repository manifest"


class Account:
    """Stands in for thewariend.com."""

    def __init__(self):
        self.requests, self.skills = [], {}
        self.approved, self.limit, self.status = False, 500, None
        self.deleted_online = set()

    def __call__(self, method, url, *, headers, timeout, json=None, params=None):
        path = url.removeprefix("https://api.example/memory")
        self.requests.append((method, path, headers.get("Authorization"), json, params))
        if self.status == "offline":
            raise httpx.ConnectError("no network")
        if self.status:
            return httpx.Response(self.status, json={"message": "Not now"})
        if path == "/connect":
            return httpx.Response(
                200,
                json={
                    "code": "public",
                    "secret": "private",
                    "check": "ABCD",
                    "url": "https://thewariend.com/musclememory/dashboard?connect=public",
                    "interval": 0.01,
                    "expires_in": 5,
                },
            )
        if path == "/connect/key":
            if not self.approved:
                self.approved = True
                return httpx.Response(202, json={})
            return httpx.Response(200, json={"key": "mmo_browser", "account": "a@example.com"})
        if path == "/computer" and method == "POST":
            return httpx.Response(200, json={"account": "a@example.com"})
        if path == "/computer" and method == "DELETE" and params["skills"]:
            self.skills.clear()
        if path == "/sync":
            results = {}
            for skill in json["skills"]:
                room = skill["id"] in self.skills or len(self.skills) < self.limit
                if skill["id"] in self.deleted_online:
                    results[skill["id"]] = "removed"
                elif room:
                    self.skills[skill["id"]] = skill
                    results[skill["id"]] = "saved"
                else:
                    results[skill["id"]] = "limit"
            for token in json["removed"]:
                self.skills.pop(token, None)
            return httpx.Response(
                200, json={"results": results, "used": len(self.skills), "limit": self.limit}
            )
        return httpx.Response(200, json={})

    def syncs(self):
        return [request for request in self.requests if request[1] == "/sync"]


@pytest.fixture
def account(monkeypatch, tmp_path, service, capsys):
    monkeypatch.setenv("MM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MM_DATABASE_URL", service.settings.database_url)
    monkeypatch.setenv("MM_ONLINE_URL", "https://api.example/memory")
    local.private_write(
        tmp_path / "home" / "config.json",
        json.dumps(
            {
                "url": "http://127.0.0.1:1",
                "tenant": "tenant-a",
                "namespace": "team",
                "database_url": service.settings.database_url,
            }
        ),
    )
    account = Account()
    monkeypatch.setattr(online.httpx, "request", account)
    monkeypatch.setattr(online, "healthy", lambda url: True)
    monkeypatch.setattr(online.webbrowser, "open", lambda url: True)
    assert Settings.from_env().database_url == service.settings.database_url
    return account


def test_nothing_is_sent_until_someone_signs_in(service, principal, account):
    learned(service, principal)
    assert online.OnlineSync(service).sync() == 0
    assert account.requests == []
    assert online.status_line().startswith("off.")


def test_signing_in_with_the_browser_uploads_skills_but_no_session(
    service,
    principal,
    account,
    capsys,
):
    skill = learned(service, principal)["procedure_token"]
    online.login(computer="Laptop")
    assert "ABCD" in capsys.readouterr().out
    file = local.home() / "online.json"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    sync = online.OnlineSync(service)
    assert sync.sync() == 1
    method, _, key, body, _ = account.syncs()[0]
    assert (method, key, body["computer"]) == ("PUT", "Bearer mmo_browser", "Laptop")
    sent = account.skills[skill]
    assert (sent["project"], sent["title"]) == ("team", "Read package.json")
    assert sent["agent"] == "python-agent"
    assert sent["body"]["steps"][0]["arguments"] == {"path": "package.json"}
    # Neither the request nor the session it came from leaves the computer.
    text = json.dumps(body)
    for private in (SECRET_REQUEST, "source_run", "training", "provenance", "evidence"):
        assert private not in text
    assert online.status_line() == "on for a@example.com, 1 of 500 skills used"


def test_only_changes_are_sent(service, principal, account):
    skill = learned(service, principal, approve=False)["procedure_token"]
    online.login(key="mmo_key")
    sync = online.OnlineSync(service)
    assert sync.sync() == 1
    assert sync.sync() == 0
    assert len(account.syncs()) == 1, "nothing changed, so nothing was asked of the website"
    service.approve(principal, skill)
    assert sync.sync() == 1
    assert account.skills[skill]["needs_review"] is False
    evaluate(service, principal, skill, "check")
    assert sync.sync() == 1
    assert account.skills[skill]["successes"] == 1
    service.delete_memory(principal, skill)
    assert sync.sync() == 0
    assert account.skills == {}


def test_a_new_computer_shows_up_before_it_has_skills(service, account):
    online.login(key="mmo_key")
    online.OnlineSync(service).sync()
    assert len(account.syncs()) == 1


def test_a_skill_deleted_on_the_website_stays_deleted(service, principal, account):
    skill = learned(service, principal, approve=False)["procedure_token"]
    online.login(key="mmo_key")
    account.deleted_online.add(skill)
    sync = online.OnlineSync(service)
    sync.sync()
    service.approve(principal, skill)
    assert sync.sync() == 0
    assert service.listing(principal, "team", "procedures")["items"], "the local skill stays"


def test_skills_over_the_limit_go_up_once_there_is_room(service, principal, account):
    account.limit = 0
    skill = learned(service, principal, approve=False)["procedure_token"]
    online.login(key="mmo_key")
    sync = online.OnlineSync(service)
    sync.sync()
    assert account.skills == {}
    assert sync.sync() == 0, "a full account is not asked again and again"
    account.limit = 500
    service.approve(principal, skill)
    sync.sync()
    assert skill in account.skills


def test_turning_it_off_on_the_website_turns_it_off_here(service, principal, account):
    learned(service, principal)
    online.login(key="mmo_key")
    account.status = 401
    sync = online.OnlineSync(service)
    sync.sync()
    asked = len(account.requests)
    sync.sync()
    assert len(account.requests) == asked
    assert "key" not in json.loads((local.home() / "online.json").read_text())
    assert "turned off from the website" in online.status_line()


def test_being_offline_is_reported_and_tried_again(service, principal, account):
    learned(service, principal)
    online.login(key="mmo_key")
    account.status = "offline"
    sync = online.OnlineSync(service)
    with pytest.raises(online.OnlineError) as failure:
        sync.sync()
    sync.note(failure.value)
    assert "could not be reached; trying again" in online.status_line()
    account.status = None
    assert sync.sync() == 1
    assert "trying again" not in online.status_line()


def test_another_database_never_replaces_the_online_copy(service, principal, account):
    learned(service, principal)
    online.login(key="mmo_key")
    connection = online.read(online.CONNECTION)
    online.write(online.CONNECTION, {**connection, "database": "another"})
    assert online.OnlineSync(service).sync() == 0
    assert account.syncs() == []


def test_signing_out(service, principal, account, capsys):
    learned(service, principal)
    online.login(key="mmo_key")
    online.OnlineSync(service).sync()
    with pytest.raises(online.OnlineError, match="already saved"):
        online.login(key="mmo_other")
    account.status = "offline"
    with pytest.raises(online.OnlineError, match="was not deleted"):
        online.logout(delete=True)
    assert online.read(online.CONNECTION)["key"], "a failed delete can be tried again"
    account.status = None
    device = online.read(online.CONNECTION)["device"]
    online.logout(delete=True)
    assert account.requests[-1][4] == {"device": device, "skills": 1}
    assert account.skills == {}
    assert online.read(online.CONNECTION) == {"device": device}
    assert online.status_line().startswith("off.")


def test_an_ended_key_never_claims_the_online_copy_was_deleted(account, monkeypatch):
    online.login("mmo_key", computer="Laptop")
    account.status = 401
    with pytest.raises(online.OnlineError, match="was not deleted"):
        online.logout(delete=True)
    assert "key" not in online.read(online.CONNECTION)


@pytest.mark.parametrize(
    "url",
    ["http://evil.example", "https://user:pass@evil.example", "file://localhost/etc/hosts"],
)
def test_the_key_only_travels_over_https(monkeypatch, url):
    monkeypatch.setenv("MM_ONLINE_URL", url)
    with pytest.raises(online.OnlineError):
        online.endpoint()
    assert not online.private_address(url)


def test_signing_in_again_does_not_wait_out_an_earlier_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("MM_HOME", str(tmp_path))
    monkeypatch.setattr(online, "CHECK_SECONDS", 0.01)
    attempts = []

    class Sync(online.OnlineSync):
        def sync(self):
            attempts.append(online.read(online.CONNECTION).get("id"))
            if attempts[-1] == "first":
                online.write(online.CONNECTION, {"id": "second"})
                raise online.OnlineError("thewariend.com could not be reached")
            self.stop.set()

    online.write(online.CONNECTION, {"id": "first"})
    sync = Sync(service=None)
    sync.start()
    sync.thread.join(timeout=5)
    sync.close()
    assert attempts == ["first", "second"]
