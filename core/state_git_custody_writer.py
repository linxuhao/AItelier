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
A delta descriptor's base is resolved within the requesting State project before
any file or Git work, with the same uniform refusal as intake admission.  A
bundle whose header has no prerequisite line is treated as a full bundle (its
optional declared base has already been authorized as a present same-project
commit), so the writer never mislabels it as a delta.
"""
from __future__ import annotations

import json
import os
import re

from core import state_git_custody as custody
from core import state_git_custody_intake as intake
from core.state_graph import StateConflict

__all__ = ["enabled", "report_git_bundle", "prepare_descriptor", "deliver_candidate"]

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


def prepare_descriptor(store, *, project_id: str, commit_sha: str,
                       descriptor: dict) -> dict:
    """Validate descriptor shape and normalize a no-prerequisite delta to full.

    The read-only base/release preflight runs before reading the source bundle
    header so unknown/foreign/released/malformed bases and released commits keep
    their uniform refusal with no file or Git side effect.  A delta descriptor
    whose bundle carries no prerequisite lines is delivered as a full descriptor
    after its declared base has been authorized as a present same-project commit.
    """
    shaped = intake._descriptor_shape(descriptor)
    if shaped["kind"] != "delta":
        return {"path": shaped["path"], "sha256": shaped["sha256"]}
    base = shaped["base_commit"]
    with store.transaction() as conn:
        if not _present_base(conn, project_id, base):
            raise StateConflict(intake.BASE_REFUSAL_MESSAGE)
        if intake._commit_released(conn, project_id, commit_sha):
            raise StateConflict(intake._released_message(commit_sha))
    try:
        header = intake.parse_bundle_header(shaped["path"])
    except StateConflict:
        # Let intake admission report its own source/header refusal after the
        # base and released checks above have already passed.
        header = None
    if header is not None and not header["prereqs"]:
        return {"path": shaped["path"], "sha256": shaped["sha256"]}
    return {"path": shaped["path"], "sha256": shaped["sha256"], "base_commit": base}


def deliver_candidate(store, *, project_id: str, commit_sha: str, descriptor: dict,
                      finalize=None) -> dict:
    """Deliver one report candidate through quarantine intake and promotion."""
    prepared = prepare_descriptor(
        store, project_id=project_id, commit_sha=commit_sha, descriptor=descriptor)
    return intake.deliver_intake(
        store, project_id=project_id, commit_sha=commit_sha,
        descriptor=prepared, finalize=finalize)
