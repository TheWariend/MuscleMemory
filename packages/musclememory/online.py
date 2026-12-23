"""Optional: save a copy of learned skills to the person's thewariend.com account.

Off until someone runs ``musclememory login``. The local server then uploads learned
skills when they change. Recorded sessions, the full request and evidence of past runs
are never sent. The key here can add, update and remove this computer's skills only.
"""

import hashlib
import json
import os
import socket
import threading
import time
import webbrowser
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import select

from .core import DomainError, InspectInput
from .local import config as local_config
from .local import healthy, home, private_write
from .security import Principal, redact
from .storage import Procedure, Revision

DEFAULT_API = "https://api.thewariend.com/api/memory"
CONNECTION, STATE = "online.json", "online-state.json"
CHECK_SECONDS = 20
FIRST_RETRY_SECONDS, LONGEST_RETRY_SECONDS = 60, 60 * 60
BATCH_SKILLS, BATCH_BYTES = 20, 1024 * 1024
MAX_SKILL_BYTES = 256 * 1024
# Skills agents can use come first, so a full account keeps the most useful ones.
ORDER = {"active": 0, "provisional": 1, "flagged": 2, "retired": 3}


class OnlineError(Exception):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def read(name):
    try:
        value = json.loads((home() / name).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write(name, value):
    """Replace the file in one step: the server and the command line both read it."""
    path = home() / name
    draft = path.with_name(f"{name}.{os.getpid()}.{threading.get_ident()}.tmp")
    private_write(draft, json.dumps(value, indent=2) + "\n")
    os.replace(draft, path)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def private_address(url):
    """HTTPS, or plain HTTP that never leaves this computer."""
    parts = urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}
    return (parts.scheme == "https" or local) and parts.username is None


def endpoint():
    url = os.getenv("MM_ONLINE_URL", DEFAULT_API).rstrip("/")
    if not private_address(url):
        raise OnlineError("MM_ONLINE_URL must be an HTTPS address without a user name")
    return url


def call(method, url, key=None, **options):
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        response = httpx.request(method, url, headers=headers, timeout=30, **options)
    except httpx.HTTPError:
        raise OnlineError("thewariend.com could not be reached") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if response.is_error:
        message = body.get("message")
        raise OnlineError(
            message
            if isinstance(message, str) and message
            else f"thewariend.com answered with an error (HTTP {response.status_code})",
            response.status_code,
        )
    return response.status_code, body


# --- what is uploaded --------------------------------------------------------


def plain_title(summary):
    """For a skill without a name. Its usual title quotes the request, which stays here."""
    files = [path.split("/")[-1] for path in summary["changes"] or summary["reads"]]
    if not files:
        return "Untitled skill"
    more = f" and {len(files) - 1} more" if len(files) > 1 else ""
    return f"{'Change' if summary['changes'] else 'Read'} {files[0]}{more}"


def skill_copy(detail):
    """The online copy of one skill: an allow-list, redacted once more before it leaves."""
    definition, summary = detail["definition"], detail["summary"]
    learning = definition.get("provenance", {}).get("learning") or {}
    proposal = learning.get("proposal") or {}

    def text(name):
        return (proposal.get(name) or {}).get("text")

    method = (
        {
            "trigger": text("trigger"),
            "principle": text("principle"),
            "adaptation": text("adaptation"),
            "preconditions": [item["text"] for item in proposal.get("preconditions") or []],
            "steps": [item["text"] for item in proposal.get("steps") or []],
        }
        if proposal
        else None
    )
    # A curated title is a new name; the definition's own title quotes the request.
    curated = proposal.get("title") if proposal.get("title") != definition.get("title") else None
    body = {
        "method": method,
        "reads": summary["reads"],
        "changes": summary["changes"],
        "edits": summary["edits"],
        "test": summary["test"],
        "checked_by": summary["checked_by"],
        "avoid": list(dict.fromkeys(definition.get("avoidance_rules") or [])),
        "recover": list(dict.fromkeys(definition.get("recovery_notes") or [])),
        "steps": [
            {
                "capability": step.get("capability"),
                "tool": step.get("source_tool"),
                "effect": step.get("effect"),
                "arguments": step.get("arguments") or {},
            }
            for step in definition["steps"]
        ],
    }
    return {
        "id": detail["procedure_token"],
        "version": detail["procedure_version"],
        "project": detail["visibility_scope"],
        "title": redact(detail["name"] or curated or plain_title(summary))[:200],
        "status": detail["lifecycle_status"],
        "needs_review": detail["needs_review"],
        "successes": detail["successes"],
        "failures": detail["failures"],
        "agent": summary["learned_by"],
        "learned_at": detail["created_at"],
        "changed_at": detail["updated_at"],
        "body": redact(body),
    }


def local_skills(service, tenant):
    """Every skill with a mark that changes whenever its online copy would."""
    with service.db.session() as session:
        rows = session.execute(
            select(
                Procedure.procedure_token,
                Procedure.namespace,
                Procedure.current_version,
                Procedure.lifecycle,
                Procedure.reviewed_at,
                Procedure.name,
                Procedure.updated_at,
                Revision.successes,
                Revision.failures,
            )
            .join(
                Revision,
                (Revision.procedure_token == Procedure.procedure_token)
                & (Revision.version == Procedure.current_version)
                & (Revision.tenant == Procedure.tenant),
            )
            .where(Procedure.tenant == tenant)
            .order_by(Procedure.updated_at.desc(), Procedure.procedure_token)
        ).all()
    rows = sorted(rows, key=lambda row: ORDER.get(row.lifecycle, 9))
    return {
        row.procedure_token: (
            row.namespace,
            digest([str(value) for value in row]),
        )
        for row in rows
    }


# --- keeping the copy current ------------------------------------------------


class OnlineSync:
    """Uploads changed skills in the background. Without a change it sends nothing."""

    def __init__(self, service):
        self.service = service
        self.stop = threading.Event()
        self.thread = None
        self.retry_at, self.delay = 0.0, 0
        self.connection = None

    def start(self):
        self.thread = threading.Thread(target=self.run, name="memory-online", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=1)

    def run(self):
        while not self.stop.is_set():
            connection = read(CONNECTION).get("id")
            if connection != self.connection:
                # Someone just signed in; they shouldn't wait out an earlier failure.
                self.connection, self.retry_at, self.delay = connection, 0.0, 0
            if time.monotonic() >= self.retry_at:
                try:
                    self.sync()
                    self.delay = 0
                except Exception as error:
                    # Being offline must never disturb recording or recall.
                    self.delay = min(
                        max(self.delay * 2, FIRST_RETRY_SECONDS), LONGEST_RETRY_SECONDS
                    )
                    self.retry_at = time.monotonic() + self.delay
                    self.note(error)
            self.stop.wait(CHECK_SECONDS)

    def note(self, error):
        message = str(error) if isinstance(error, OnlineError) else "Skills could not be saved"
        connection, state = read(CONNECTION), read(STATE)
        if state.get("connection") != connection.get("id"):
            state = {"connection": connection.get("id"), "skills": {}}
        if connection.get("key") and state.get("error") != message:
            write(STATE, {**state, "error": message})

    def sync(self):
        """Send what changed since the last upload. Returns how many skills were sent."""
        connection = read(CONNECTION)
        if not connection.get("key"):
            return 0
        if connection.get("database") != digest(self.service.settings.database_url):
            # Another database holds other skills; comparing them would delete this copy.
            return 0
        state = read(STATE)
        if state.get("connection") != connection["id"]:
            state = {"connection": connection["id"], "skills": {}}
        known = state["skills"]
        tenant = local_config()["tenant"]
        current = local_skills(self.service, tenant)
        gone = [token for token in known if token not in current]
        changed = [
            token
            for token, (_, mark) in current.items()
            if known.get(token, {}).get("mark") != mark
            and known.get(token, {}).get("result") != "removed"
        ]
        first = "synced_at" not in state
        if not (gone or changed or first):
            if state.get("error"):
                write(STATE, {key: value for key, value in state.items() if key != "error"})
            return 0
        # A change is a good moment to try again what did not fit before.
        waiting = [
            token
            for token in current
            if known.get(token, {}).get("result") == "limit" and token not in changed
        ]
        sent = 0
        try:
            for skills, removed in self.batches(tenant, current, changed + waiting, gone):
                _, answer = call(
                    "PUT",
                    connection["api"] + "/sync",
                    connection["key"],
                    json={
                        "device": connection["device"],
                        "computer": connection["computer"],
                        "skills": skills,
                        "removed": removed,
                    },
                )
                results = answer.get("results") or {}
                for skill in skills:
                    known[skill["id"]] = {
                        "mark": current[skill["id"]][1],
                        "result": results.get(skill["id"], "saved"),
                    }
                for token in removed:
                    known.pop(token, None)
                sent += len(skills)
                state.update(
                    used=answer.get("used"), limit=answer.get("limit"), synced_at=int(time.time())
                )
                state.pop("error", None)
                if read(CONNECTION).get("id") != connection["id"]:
                    return sent  # Signed out while this was running.
                write(STATE, state)
        except OnlineError as error:
            if error.status != 401:
                raise
            # Turned off from the website: forget the key and stay off.
            if read(CONNECTION).get("id") == connection["id"]:
                write(CONNECTION, {"device": connection["device"], "ended": True})
                (home() / STATE).unlink(missing_ok=True)
        return sent

    def batches(self, tenant, current, tokens, gone):
        """Removals go first, so they make room for new skills in a full account."""
        for start in range(0, len(gone), 200):
            yield [], gone[start : start + 200]
        skills, size = [], 0
        for token in tokens:
            principal = Principal("online-copy", tenant, {current[token][0]: ["read"]})
            try:
                detail = self.service.inspect(principal, InspectInput(procedure_token=token))
            except DomainError as error:
                if error.status == 404:
                    continue  # Deleted a moment ago; the next round removes the copy.
                raise
            skill = skill_copy(detail)
            length = len(json.dumps(skill["body"]))
            if length > MAX_SKILL_BYTES:
                # Keep the readable part; the recorded steps are the long part.
                skill["body"]["steps"], length = [], MAX_SKILL_BYTES
            if skills and (len(skills) >= BATCH_SKILLS or size + length > BATCH_BYTES):
                yield skills, []
                skills, size = [], 0
            skills.append(skill)
            size += length
        if skills or not gone:
            yield skills, []


# --- commands ----------------------------------------------------------------


def login(key=None, computer=None, open_browser=True):
    """Connect this computer to a thewariend.com account and start saving skills online."""
    settings = local_config()
    api = endpoint()
    before = read(CONNECTION)
    if before.get("key"):
        raise OnlineError(
            f"Skills are already saved online for {before.get('account')}. "
            "To change the account, run: musclememory logout"
        )
    device = before.get("device") or str(uuid4())
    computer = (computer or socket.gethostname() or "My computer")[:80]
    if key:
        _, answer = call(
            "POST", api + "/computer", key, json={"device": device, "computer": computer}
        )
    else:
        key, answer = browser_login(api, device, computer, open_browser)
    from .config import Settings

    write(
        CONNECTION,
        {
            "api": api,
            "id": str(uuid4()),
            "device": device,
            "computer": computer,
            "account": answer.get("account"),
            "key": key,
            "database": digest(Settings.from_env().database_url),
        },
    )
    print(f"✓ Signed in as {answer.get('account')}. Learned skills are now saved online.")
    print("  See them at https://thewariend.com/musclememory/dashboard")
    if not healthy(settings["url"]):
        print("  MuscleMemory isn't running yet. Run: musclememory start")


def browser_login(api, device, computer, open_browser):
    _, started = call("POST", api + "/connect", json={"device": device, "computer": computer})
    url = str(started.get("url") or "")
    if not private_address(url):
        raise OnlineError("The sign-in address was not secure")
    print(f"Sign in with your browser, and check that it shows this code: {started['check']}")
    if not (open_browser and webbrowser.open(url)):
        print(url)
    print("Waiting…", flush=True)
    deadline = time.monotonic() + float(started.get("expires_in") or 600)
    while time.monotonic() < deadline:
        time.sleep(float(started.get("interval") or 2))
        try:
            status, answer = call(
                "POST",
                api + "/connect/key",
                json={"code": started["code"], "secret": started["secret"]},
            )
        except OnlineError as error:
            if error.status in {0, 429} or error.status >= 500:
                continue
            raise
        if status == 200 and answer.get("key"):
            return answer["key"], answer
    raise OnlineError("The sign-in was not finished in time. Run it again")


def logout(delete=False):
    """Stop saving skills online. Skills on this computer always stay."""
    connection = read(CONNECTION)
    if not connection.get("key"):
        print("Skills are not saved online.")
        return
    try:
        call(
            "DELETE",
            connection["api"] + "/computer",
            connection["key"],
            params={"device": connection["device"], "skills": int(delete)},
        )
    except OnlineError as error:
        if error.status == 401 and delete:
            # The key ended, so trying again cannot help; the website still can.
            write(CONNECTION, {"device": connection["device"], "ended": True})
            (home() / STATE).unlink(missing_ok=True)
            raise OnlineError(
                "This computer was already turned off, so its online copy was not deleted. "
                "Delete it at https://thewariend.com/musclememory/dashboard"
            ) from None
        if error.status != 401:
            if delete:
                raise OnlineError(f"The online copy was not deleted: {error}") from None
            print(f"  {error}. You can remove this computer on the website.")
    write(CONNECTION, {"device": connection["device"]})
    (home() / STATE).unlink(missing_ok=True)
    print("✓ Skills are no longer saved online.")
    print(
        "  This computer's online copy was deleted."
        if delete
        else "  The copy already online stays until you delete it on the website."
    )


def status_line():
    connection, state = read(CONNECTION), read(STATE)
    if connection.get("ended"):
        return "turned off from the website. To turn it on: musclememory login"
    if not connection.get("key"):
        return "off. To save skills to your account: musclememory login"
    line = f"on for {connection.get('account')}"
    if state.get("limit"):
        line += f", {state.get('used')} of {state['limit']} skills used"
    if state.get("error"):
        line += f" ({state['error']}; trying again)"
    return line
