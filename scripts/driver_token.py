#!/usr/bin/env python3
"""Register (or rotate) a LAN driver and store its token in its 0600 file.

    python3 scripts/driver_token.py register codex --display-name "Codex driver"
    python3 scripts/driver_token.py rotate grok-bot
    python3 scripts/driver_token.py self-register <id> --display-name "<name>" [--rotate]
    python3 scripts/driver_token.py member <driver_id> <project_id> [--status member|removed] [--expected-revision N] [--reason "<why>"]

`self-register` is the self-service path for a NEW LAN driver on the shared
account (design D11): it is idempotent (a token file that already authenticates
as <id> is left alone), refuses to replace the token of a driver that already
exists unless --rotate is given, never creates an admin driver and never
touches `owner-cli` or `public`.

`member` is the owner-side admin command for project membership: it wraps the
validated `PUT /api/drivers/<id>/projects/<project_id>` call (same status/
revision/reason checks), is idempotent (repeating the current status reports
the existing membership revision without a write), and prints the resulting
membership revision. It refuses non-admin credentials, unknown drivers or
projects and invalid input without changing anything.

Talks to the running server over loopback (127.0.0.1:4444) with the OWNER's
credential (the legacy admin token = `owner-cli`, or an is_admin driver token
resolved by core/driver_credentials.py). The new token goes straight into
~/.aitelier-drivers/<id>.token (dir 0700, file 0600) and is never printed.
The driver process then runs with AITELIER_DRIVER_ID=<id> (or
AITELIER_DRIVER_TOKEN_FILE=<path>). See docs/driver-identity.md.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.driver_credentials import (
    CredentialError,
    auth_headers,
    drivers_dir,
    read_token_file,
    token_file_for,
)

_BASE = os.environ.get("AITELIER_URL", "http://127.0.0.1:4444").rstrip("/")


def _owner_headers() -> dict:
    env = dict(os.environ)
    # The OWNER registers drivers: never the target driver's own token.
    for key in ("AITELIER_DRIVER_TOKEN", "AITELIER_DRIVER_TOKEN_FILE", "AITELIER_DRIVER_ID"):
        env.pop(key, None)
    owner_file = os.environ.get("AITELIER_OWNER_TOKEN_FILE")
    if owner_file:
        env["AITELIER_DRIVER_TOKEN_FILE"] = owner_file
    if not env.get("AITELIER_ADMIN_TOKEN"):
        dotenv = Path(__file__).resolve().parents[1] / ".env"
        for line in dotenv.read_text().splitlines() if dotenv.exists() else []:
            line = line.strip().removeprefix("export ")
            if line.startswith("AITELIER_ADMIN_TOKEN="):
                env["AITELIER_ADMIN_TOKEN"] = line.split("=", 1)[1].strip().strip("\"'")
    return auth_headers(environ=env)


def _call(method: str, path: str, body: dict | None, headers: dict,
          missing_ok: bool = False) -> dict | None:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(_BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        # The server never echoes a token in an error; still, print only the detail.
        try:
            detail = json.loads(exc.read()).get("detail")
        except (ValueError, AttributeError):
            detail = None
        raise SystemExit(f"{method} {path} -> HTTP {exc.code}: {detail}")


def write_token_file(driver_id: str, token: str, home: Path | None = None) -> Path:
    directory = drivers_dir(home)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = token_file_for(driver_id, home)
    tmp = path.with_suffix(".token.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


RESERVED_IDS = frozenset({"owner-cli", "public"})


class SelfRegisterRefused(SystemExit):
    """A refusal that must not change anything (exit code 3)."""

    def __init__(self, message: str):
        super().__init__(3)
        self.message = message


class MemberRefused(SystemExit):
    """A membership refusal that must not change anything (exit code 3)."""

    def __init__(self, message: str):
        super().__init__(3)
        self.message = message


DEFAULT_MEMBER_REASON = "membership updated via scripts/driver_token.py member"


def set_membership(driver_id: str, project_id: str, *, status: str = "member",
                   expected_revision: int | None = None, reason: str | None = None,
                   headers: dict | None = None, call=None) -> dict:
    """Add/update a driver's project membership through the admin PUT route.

    Idempotent: when the driver already has ``status`` for the project (and an
    explicit ``expected_revision``, if given, matches) nothing is written and
    the existing membership revision is reported. Otherwise it sends the PUT
    with ``expected_revision`` (the current membership revision when omitted)
    and reports the new membership revision.
    """
    call = call or _call
    if status not in ("member", "removed"):
        raise MemberRefused("status must be member or removed")
    if not isinstance(driver_id, str) or not driver_id:
        raise MemberRefused("driver_id must be non-empty text")
    if not isinstance(project_id, str) or not project_id:
        raise MemberRefused("project_id must be non-empty text")
    text_reason = DEFAULT_MEMBER_REASON if reason is None else reason
    if not isinstance(text_reason, str) or not text_reason.strip() or len(text_reason) > 2000:
        raise MemberRefused("reason must be 1..2000 characters of non-blank text")
    text_reason = text_reason.strip()
    if headers is None:
        headers = _owner_headers()
    if not headers:
        raise MemberRefused("no owner credential on this account (AITELIER_ADMIN_TOKEN in ~/AItelier/.env)")
    current = call("GET", f"/api/drivers/{driver_id}", None, headers, missing_ok=True)
    if current is None:
        raise MemberRefused(f"no driver '{driver_id}'")
    entry = next((m for m in current.get("projects", []) if m.get("project_id") == project_id), None)
    current_revision = entry["revision"] if entry else 0
    if expected_revision is None:
        expected_revision = current_revision
    elif type(expected_revision) is not int or expected_revision != current_revision:
        raise MemberRefused(f"membership revision is {current_revision}, not {expected_revision}; reload")
    if entry is not None and entry.get("status") == status:
        membership = {"project_id": project_id, "driver_id": driver_id,
                      "status": entry["status"], "revision": entry["revision"]}
        return {"driver_id": driver_id, "project_id": project_id, "changed": False,
                "revision": entry["revision"], "membership": membership}
    result = call("PUT", f"/api/drivers/{driver_id}/projects/{project_id}",
                  {"status": status, "expected_revision": expected_revision, "reason": text_reason},
                  headers)
    membership = dict(result)
    return {"driver_id": membership.get("driver_id", driver_id),
            "project_id": membership.get("project_id", project_id),
            "changed": True, "revision": membership["revision"], "membership": membership}


def self_register(driver_id: str, display_name: str, *, rotate: bool = False,
                  host_label: str | None = None, home: Path | None = None,
                  owner_headers=None, call=None) -> dict:
    """Give the calling driver its own token file; see the module docstring."""
    call = call or _call
    host_label = host_label or socket.gethostname()
    if driver_id in RESERVED_IDS:
        raise SelfRegisterRefused(f"'{driver_id}' is reserved and cannot be self-registered")
    path = token_file_for(driver_id, home)
    if path.exists() and not rotate:
        me = call("GET", "/api/drivers/me", None,
                  {"X-AItelier-Driver-Token": read_token_file(path)}, missing_ok=True)
        if me and me.get("driver_id") == driver_id:
            return {"status": "already_registered", "driver_id": driver_id, "token_file": str(path)}
        raise SelfRegisterRefused(
            f"{path} exists but does not authenticate as driver:{driver_id}; "
            "rerun with --rotate to issue a new token (the old one stops working)")
    headers = owner_headers() if owner_headers else _owner_headers()
    if not headers:
        raise SelfRegisterRefused("no owner credential on this account (AITELIER_ADMIN_TOKEN in ~/AItelier/.env)")
    me = call("GET", "/api/drivers/me", None, headers, missing_ok=True) or {}
    if me.get("enabled") is False:
        raise SelfRegisterRefused("driver identity is not enabled on this server (AITELIER_DRIVER_IDENTITY)")
    existing = call("GET", f"/api/drivers/{driver_id}", None, headers, missing_ok=True)
    if existing is not None and not rotate:
        raise SelfRegisterRefused(
            f"driver:{driver_id} already exists and its token is not in {path}; "
            "use your existing token file, or rerun with --rotate to replace it")
    if existing is not None:
        result = call("POST", f"/api/drivers/{driver_id}/rotate",
                      {"expected_revision": existing["revision"]}, headers)
        status = "rotated"
    else:
        result = call("POST", "/api/drivers", {"driver_id": driver_id, "display_name": display_name,
                                                "host_label": host_label, "is_admin": False}, headers)
        status = "registered"
    written = write_token_file(driver_id, result.pop("token"), home)
    return {"status": status, "driver_id": driver_id, "token_file": str(written)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    reg = sub.add_parser("register")
    reg.add_argument("driver_id")
    reg.add_argument("--display-name", required=True)
    reg.add_argument("--host-label", default=socket.gethostname(),
                     help="the machine the driver runs on (default: this one)")
    reg.add_argument("--admin", action="store_true")
    rot = sub.add_parser("rotate")
    rot.add_argument("driver_id")
    selfreg = sub.add_parser("self-register")
    selfreg.add_argument("driver_id")
    selfreg.add_argument("--display-name", default=None)
    selfreg.add_argument("--host-label", default=socket.gethostname(),
                         help="the machine the driver runs on (default: this one)")
    selfreg.add_argument("--rotate", action="store_true")
    mem = sub.add_parser("member")
    mem.add_argument("driver_id")
    mem.add_argument("project_id")
    mem.add_argument("--status", choices=("member", "removed"), default="member")
    mem.add_argument("--expected-revision", type=int, default=None)
    mem.add_argument("--reason", default=None)
    options = parser.parse_args(argv)
    if options.command == "self-register":
        try:
            result = self_register(options.driver_id, options.display_name or options.driver_id,
                                   rotate=options.rotate, host_label=options.host_label)
        except SelfRegisterRefused as exc:
            print(exc.message, file=sys.stderr)
            return 3
        except CredentialError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    try:
        headers = _owner_headers()
    except CredentialError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not headers:
        print("No owner credential (AITELIER_ADMIN_TOKEN or AITELIER_OWNER_TOKEN_FILE).", file=sys.stderr)
        return 2
    if options.command == "member":
        try:
            result = set_membership(options.driver_id, options.project_id, status=options.status,
                                    expected_revision=options.expected_revision,
                                    reason=options.reason, headers=headers)
        except MemberRefused as exc:
            print(exc.message, file=sys.stderr)
            return 3
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if options.command == "register":
        result = _call("POST", "/api/drivers", {"driver_id": options.driver_id,
                                                "display_name": options.display_name,
                                                "host_label": options.host_label,
                                                "is_admin": options.admin}, headers)
    else:
        current = _call("GET", f"/api/drivers/{options.driver_id}", None, headers)
        result = _call("POST", f"/api/drivers/{options.driver_id}/rotate",
                       {"expected_revision": current["revision"]}, headers)
    path = write_token_file(options.driver_id, result.pop("token"))
    result.pop("token_notice", None)
    print(json.dumps({"driver": result["driver"], "token_file": str(path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
