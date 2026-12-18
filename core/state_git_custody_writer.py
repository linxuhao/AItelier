"""Default-off writer switch: retain external Git candidates in platform custody.

Design authority: design/state_platform_git_custody.md sections 3.1, 3.2 and
5.1 item 1.  When ``AITELIER_STATE_GIT_CUSTODY`` is explicitly enabled, a
git-sha1 candidate report is delivered through the quarantine intake path in
``core.state_git_custody_intake``: the payload is copied, verified, packed and
promoted outside any State SQLite write transaction, and the external
observation, event, artifact and custody rows commit atomically in the intake's
short final transaction through its ``finalize`` hook.  When the flag is off
this module is never called and the existing State DB bundle path is unchanged.

Report descriptors use the existing ``git_bundle`` object: a full bundle carries
``{"path", "sha256"}``; a delta descriptor adds the declared ``base_commit``.
A delta descriptor's base is resolved within the requesting State project and a
released candidate commit is refused before the producer report is read or any
file or Git work, with the same uniform refusal as intake admission.  A refused
or rolled-back candidate retains no report-store artifact; authenticated report
bytes are persisted only after the final custody transaction commits.
Delta-versus-full classification is made from the authenticated quarantine copy
that admission copied and hashed, never from the unauthenticated producer source
path: a bundle whose copied header has no prerequisite line is admitted as a
full bundle after the declared base preflight has passed.
"""
from __future__ import annotations

import json
import os
import re

from core import state_git_custody as custody
from core import state_git_custody_intake as intake
from core.state_graph import StateConflict

__all__ = ["enabled", "report_git_bundle", "check_release_precondition",
           "prepare_descriptor", "deliver_candidate"]

_DESCRIPTOR_MESSAGE = (
    "git-sha1 candidate requires git_bundle with absolute local path and sha256")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_FULL_KEYS = frozenset({"path", "sha256"})
_DELTA_KEYS = frozenset({"path", "sha256", "base_commit"})


def enabled() -> bool:
    """Whether the platform Git custody writer switch is explicitly enabled."""
    return custody.enabled()


def report_git_bundle(report_bytes: bytes) -> dict:
    """Extract the validated ``git_bundle`` descriptor from a candidate report."""
    try:
        document = json.loads(report_bytes)
    except (UnicodeDecodeError, ValueError) as exc:
        raise StateConflict(_DESCRIPTOR_MESSAGE) from exc
    bundle = document.get("git_bundle") if isinstance(document, dict) else None
    if not isinstance(bundle, dict):
        raise StateConflict(_DESCRIPTOR_MESSAGE)
    keys = frozenset(bundle)
    if keys not in (_FULL_KEYS, _DELTA_KEYS):
        raise StateConflict(_DESCRIPTOR_MESSAGE)
    path = bundle["path"]
    digest = bundle["sha256"]
    if (not isinstance(path, str) or not path or "\x00" in path
            or not os.path.isabs(path)
            or not isinstance(digest, str)
            or not _SHA256_RE.fullmatch(digest)):
        raise StateConflict(_DESCRIPTOR_MESSAGE)
    descriptor = {"path": path, "sha256": digest}
    if keys == _DELTA_KEYS:
        descriptor["base_commit"] = bundle["base_commit"]
    return descriptor


def _present_base(conn, project_id: str, raw_base) -> bool:
    candidate = raw_base if isinstance(raw_base, str) else ""
    return conn.execute(
        "SELECT 1 FROM state_git_custody WHERE project_id=? AND commit_sha=? "
        "AND state='present'", (project_id, candidate)).fetchone() is not None


def check_release_precondition(conn, *, project_id: str, commit_sha: str) -> None:
    """Refuse a released candidate commit using only State custody rows.

    A non-string commit digest is not a bindable SQLite value; the caller's
    artifact shape validation raises the typed refusal for it instead.
    """
    if not isinstance(commit_sha, str):
        return
    if intake._commit_released(conn, project_id, commit_sha):
        raise StateConflict(intake._released_message(commit_sha))


def prepare_descriptor(store, *, project_id: str, commit_sha: str,
                       descriptor: dict) -> dict:
    """Validate descriptor shape and run read-only base/release preflight.

    The preflight touches only State rows, never the source bundle or Git, so
    unknown/foreign/released/malformed bases and released commits keep their
    uniform refusal with zero filesystem side effects.  Delta-versus-full
    classification happens later against the authenticated quarantine copy.
    """
    shaped = intake._descriptor_shape(descriptor)
    with store.transaction() as conn:
        if shaped["kind"] == "delta" and not _present_base(
                conn, project_id, shaped["base_commit"]):
            raise StateConflict(intake.BASE_REFUSAL_MESSAGE)
        check_release_precondition(
            conn, project_id=project_id, commit_sha=commit_sha)
    prepared = {"path": shaped["path"], "sha256": shaped["sha256"]}
    if shaped["kind"] == "delta":
        prepared["base_commit"] = shaped["base_commit"]
    return prepared


def deliver_candidate(store, *, project_id: str, commit_sha: str, descriptor: dict,
                      finalize=None, prepared_descriptor: dict | None = None) -> dict:
    """Deliver one report candidate through quarantine intake and promotion."""
    prepared = (prepared_descriptor if prepared_descriptor is not None else
                prepare_descriptor(store, project_id=project_id,
                                   commit_sha=commit_sha, descriptor=descriptor))
    return intake.deliver_intake(
        store, project_id=project_id, commit_sha=commit_sha,
        descriptor=prepared, finalize=finalize, normalize_no_prereq_delta=True)
