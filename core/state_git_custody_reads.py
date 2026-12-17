"""Reader side of the default-off per-project platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 3.1, 4, 5.1
items 2-5 and 8.2-8.4.  This module contains only metadata readers and the
incremental materializer:

* ``materialize_project_base`` resolves a base commit for one State project:
  a present ``state_git_custody`` row is authoritative (coexistence precedence
  C1) and the exact custody ref is fetched incrementally from that project's
  platform repository into the destination under the repository's shared lock,
  then commit/tree/closure connectivity are verified.  Released, missing,
  corrupt, foreign and unassigned commits are refused without ever falling back
  from a present platform row to another project or to the old store.
* ``git_artifact_metadata`` answers ``get_attempt.git_artifact`` from metadata
  only (old artifact row and old/new release ledgers), with no Git command and
  no bundle/object read.
* ``producer_artifact_identity`` resolves reference/closure identity (never
  bundle bytes) for review-input producer references and State attempts.
* ``project_bases`` returns the requesting project's newest present custody
  commits for the project-scoped ``bundle_bases`` State read.

Legacy rows (no ``state_git_custody`` row anywhere for the commit) return
``None`` from ``materialize_project_base`` so the caller keeps today's old-store
behavior.  The feature flag stays default-off: this reader never creates a
custody root or repository.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import subprocess

from core import closed_git, state_git_custody as custody
from core.state_graph import StateConflict

__all__ = [
    "PLATFORM_CUSTODY_LABEL", "UNIFORM_MISSING_PREFIX",
    "materialize_project_base", "git_artifact_metadata",
    "producer_artifact_identity", "project_bases",
]

PLATFORM_CUSTODY_LABEL = "platform_git_repo"
UNIFORM_MISSING_PREFIX = "expected Git artifact"
_MAX_RETURNED_BASES = 40
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")


def _missing_refusal(commit_sha: str) -> StateConflict:
    """The one refusal for an absent/foreign/unassigned 40-hex commit.

    It is the same text the legacy path produces for a random 40-hex commit
    absent from the source repository, so a foreign custody commit is not an
    existence oracle.  The refusal carries no Git command, ref change or
    filesystem side effect.
    """
    return StateConflict(f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual None")


def _commit_sha(value, label: str = "commit") -> str:
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 40 lowercase hexadecimal characters")
    return value


def _custody_row(conn, project_id: str, commit_sha: str):
    try:
        row = conn.execute(
            "SELECT project_id, commit_sha, tree_sha, bundle_sha256, closure_sha256, "
            "intake_kind, base_commit_sha, ref_name, state, created_at, released_at "
            "FROM state_git_custody WHERE project_id=? AND commit_sha=?",
            (project_id, commit_sha)).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else dict(row)


def _commit_has_any_custody_row(conn, commit_sha: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM state_git_custody WHERE commit_sha=? LIMIT 1",
            (commit_sha,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _custody_release_row(conn, row: dict, *, disclose_actor: bool = True):
    """The new release-ledger row naming this custody row, metadata only."""
    columns = ("bundle_sha256,commit_sha,released_at,actor,rule" if disclose_actor
               else "bundle_sha256,commit_sha,released_at,rule")
    try:
        hit = conn.execute(
            f"SELECT {columns} FROM state_git_custody_releases "
            "WHERE bundle_sha256=? OR commit_sha=? ORDER BY released_at DESC LIMIT 1",
            (row.get("bundle_sha256"), row.get("commit_sha"))).fetchone()
    except sqlite3.Error:
        hit = None
    if hit is None:
        return None
    found = dict(hit)
    if disclose_actor and "actor" not in found:
        found["actor"] = None
    if "rule" not in found:
        found["rule"] = None
    return found


def _released_refusal(commit_sha: str, row: dict, release) -> StateConflict:
    digest = row.get("bundle_sha256") or row.get("closure_sha256") or ""
    if release is not None and release.get("released_at"):
        actor = release.get("actor") or "unknown"
        rule = release.get("rule") or "unknown"
        return StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}, bundle {digest}; actual Git bundle "
            f"{digest} was released {release['released_at']} by {actor} under {rule}; "
            "the identity row remains and a new candidate must supply the bytes again")
    at = row.get("released_at") or "an unspecified time"
    return StateConflict(
        f"{UNIFORM_MISSING_PREFIX} {commit_sha}, bundle {digest}; actual Git custody "
        f"commit {commit_sha} was released at {at}; released bytes are never served")


def _platform_repo_path(conn, project_id: str, commit_sha: str) -> Path:
    """Resolve and validate the exact project repository path from its mapping."""
    try:
        mapping = conn.execute(
            "SELECT repo_key FROM state_git_projects WHERE project_id=?",
            (project_id,)).fetchone()
    except sqlite3.Error:
        mapping = None
    if mapping is None:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody project "
            "repository mapping is missing")
    expected_key = custody.repo_key(project_id)
    if mapping["repo_key"] != expected_key:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody project "
            "repository mapping conflicts")
    return custody.project_repo_path(project_id)


def _verify_platform_repo(repo: Path, commit_sha: str) -> None:
    if not os.path.lexists(repo):
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            "project repository is missing")
    try:
        custody._verify_project_repo(repo)
    except StateConflict as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"repository is invalid: {exc}") from exc


def _destination_repository(destination, commit_sha: str):
    if not destination:
        raise StateConflict(f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual source repository missing")
    path = str(destination)
    try:
        config = closed_git.config_list(path)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            "Git artifact destination import refused: " + type(exc).__name__) from exc
    if any(key.startswith("url.") and key.endswith((".insteadof", ".pushinsteadof"))
           for key, _ in config):
        raise StateConflict("Git artifact destination import refused: "
                            "destination config rewrites transport URLs")
    return path


def _delete_destination_ref(destination: str, ref: str) -> None:
    try:
        closed_git.run(destination, "update-ref", "-d", ref, timeout=120)
    except Exception:  # noqa: BLE001 - best-effort cleanup of a failed import
        pass


def _fetch_and_verify(platform_repo: Path, destination: str, commit_sha: str,
                      tree_sha: str) -> None:
    ref = custody.custody_ref(commit_sha)
    destination_ref = "refs/aitelier/artifacts/" + commit_sha
    try:
        with closed_git.repo_lock(destination):
            try:
                closed_git.transport(
                    destination, "fetch", "--no-tags", "--no-recurse-submodules",
                    "--no-auto-gc", "--", str(platform_repo),
                    ref + ":" + destination_ref,
                    profile=("file", ("protocol.file.allow=always",)), timeout=120)
                actual = closed_git.out(destination, "rev-parse", destination_ref + "^{commit}")
                actual_tree = closed_git.out(destination, "rev-parse", commit_sha + "^{tree}")
                if actual != commit_sha:
                    raise StateConflict(
                        f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody "
                        f"fetch resolved {actual}")
                if actual_tree != tree_sha:
                    raise StateConflict(
                        f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody "
                        f"tree {actual_tree} differs from recorded {tree_sha}")
                connectivity = closed_git.run(
                    destination, "rev-list", "--objects", "--missing=print", commit_sha,
                    timeout=120)
                if connectivity.returncode != 0:
                    detail = (connectivity.stderr or connectivity.stdout or "").strip()[:300]
                    raise StateConflict(
                        f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody "
                        f"closure check failed: {detail}")
                missing = [line for line in connectivity.stdout.splitlines() if line.startswith("?")]
                if missing:
                    raise StateConflict(
                        f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody "
                        f"closure is missing {len(missing)} object(s)")
            except StateConflict:
                _delete_destination_ref(destination, destination_ref)
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                _delete_destination_ref(destination, destination_ref)
                raise StateConflict(
                    f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody "
                    f"materialization failed: {type(exc).__name__}") from exc
    except StateConflict:
        raise
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual destination repository "
            f"unavailable: {type(exc).__name__}") from exc


def materialize_project_base(store, project_id: str, commit_sha: str, destination):
    """Resolve and materialize one base for ``project_id``.

    Returns ``None`` only when no ``state_git_custody`` row exists anywhere for
    ``commit_sha`` (legacy rows keep today's old-store/source behavior).  A
    present same-project custody row is materialized from that project's
    platform repository; a released row is refused as released; a commit with a
    custody row in another project (foreign/unassigned) is refused uniformly
    with the same text as an absent 40-hex commit and without Git or ref side
    effects.
    """
    commit_sha = _commit_sha(commit_sha, "base commit")
    if not isinstance(project_id, str) or not project_id:
        raise StateConflict("State project id must be a non-empty string")
    with store.transaction() as conn:
        row = _custody_row(conn, project_id, commit_sha)
        if row is None:
            if _commit_has_any_custody_row(conn, commit_sha):
                raise _missing_refusal(commit_sha)
            return None
        if row["state"] == "released":
            release = _custody_release_row(conn, row, disclose_actor=True)
            raise _released_refusal(commit_sha, row, release)
        if row["state"] != "present":
            raise StateConflict(
                f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual custody row state is malformed")
        platform_repo = _platform_repo_path(conn, project_id, commit_sha)
    _verify_platform_repo(platform_repo, commit_sha)
    destination_path = _destination_repository(destination, commit_sha)
    # Materialization holds the project repository's shared lock for the whole
    # fetch and verification (design section 4); GC/repack cannot replace packs
    # under it while other shared readers and intakes still run concurrently.
    try:
        with custody.shared_repo_lock(platform_repo):
            current = custody.ref_value(platform_repo, custody.custody_ref(commit_sha))
            if current is None:
                raise StateConflict(
                    f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody ref "
                    f"{custody.custody_ref(commit_sha)} is missing")
            if current != commit_sha:
                raise StateConflict(
                    f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody ref "
                    f"points to {current}")
            _fetch_and_verify(platform_repo, destination_path, commit_sha, row["tree_sha"])
    except StateConflict:
        raise
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody repository "
            f"is unavailable: {type(exc).__name__}") from exc
    return {
        "commit_sha": commit_sha,
        "tree_sha": row["tree_sha"],
        "bundle_sha256": row["bundle_sha256"],
        "closure_sha256": row["closure_sha256"],
        "retained_ref": custody.closure_ref(row["closure_sha256"]),
        "custody": PLATFORM_CUSTODY_LABEL,
        "legacy_cas_path": None,
    }


def git_artifact_metadata(conn, project_id: str, commit_sha: str, *, trusted: bool):
    """Metadata-only ``get_attempt.git_artifact`` answer (no Git/bytes read).

    A present custody row wins over every release-ledger row (C1).  With no
    present custody row, a release row in either ledger answers released.  Actor
    disclosure stays exactly the trusted-vs-public subset built by
    ``custody_metadata``.
    """
    from core.state_git_artifacts import bundle_release, custody_metadata
    custody_row = _custody_row(conn, project_id, commit_sha) if trusted else None
    artifact = conn.execute(
        "SELECT commit_sha,tree_sha,bundle_sha256,retained_ref "
        "FROM state_git_artifacts WHERE commit_sha=?", (commit_sha,)).fetchone()
    if custody_row is not None and custody_row["state"] == "present":
        closure_digest = custody_row["closure_sha256"]
        row = {
            "commit_sha": commit_sha,
            "tree_sha": custody_row["tree_sha"],
            "bundle_sha256": closure_digest,
            "retained_ref": custody.closure_ref(closure_digest),
        }
        return custody_metadata(row, None, disclose_actor=trusted)
    release = None
    if artifact is not None:
        release = bundle_release(conn, artifact["bundle_sha256"], disclose_actor=trusted)
    if custody_row is not None and custody_row["state"] == "released":
        if release is None:
            release = _custody_release_row(conn, custody_row, disclose_actor=trusted)
        if release is None:
            release = {"released_at": custody_row["released_at"], "actor": None, "rule": None}
        if artifact is None:
            row = {
                "commit_sha": commit_sha,
                "tree_sha": custody_row["tree_sha"],
                "bundle_sha256": custody_row["closure_sha256"],
                "retained_ref": custody.closure_ref(custody_row["closure_sha256"]),
            }
        else:
            row = dict(artifact)
        return custody_metadata(row, release, disclose_actor=trusted)
    if artifact is not None:
        return custody_metadata(artifact, release, disclose_actor=trusted)
    return None


def producer_artifact_identity(conn, project_id: str, artifact: str, *, trusted: bool = True,
                               require_reference: bool = True):
    """Resolve a producer's artifact/closure reference identity without bytes.

    Artifact identity remains the commit SHA (``artifact_ref``).  The returned
    dict carries the metadata identity (tree, closure digest, retained ref,
    custody label) resolved from the project's present custody row first, then
    the legacy artifact row.  A missing reference is refused when
    ``require_reference`` is set (external git-sha1 candidates must have a
    retained identity); legacy workflow candidates without an artifact row keep
    today's reference-integrity behavior (returns None).  No bundle/object bytes
    or Git commands are read here.
    """
    commit_sha = _commit_sha(artifact, "producer artifact")
    if trusted:
        custody_row = _custody_row(conn, project_id, commit_sha)
        if custody_row is not None:
            if custody_row["state"] == "released":
                release = _custody_release_row(conn, custody_row, disclose_actor=True)
                raise _released_refusal(commit_sha, custody_row, release)
            if custody_row["state"] != "present":
                raise StateConflict(
                    f"review input producer artifact {commit_sha} has an unavailable custody row")
            return {
                "tree_sha": custody_row["tree_sha"],
                "closure_sha256": custody_row["closure_sha256"],
                "retained_ref": custody.closure_ref(custody_row["closure_sha256"]),
                "custody": PLATFORM_CUSTODY_LABEL,
            }
        if _commit_has_any_custody_row(conn, commit_sha):
            raise StateConflict(
                f"review input producer artifact {commit_sha} has no present custody row in this project")
    from core.state_git_artifacts import bundle_release, git_custody
    artifact_row = conn.execute(
        "SELECT tree_sha, bundle_sha256, retained_ref FROM state_git_artifacts "
        "WHERE commit_sha=?", (commit_sha,)).fetchone()
    if artifact_row is None:
        if require_reference:
            raise StateConflict(f"review input producer artifact {commit_sha} reference is missing")
        return None
    try:
        custody_label, _, embedded = git_custody(artifact_row["retained_ref"])
        if embedded is not None and embedded != artifact_row["bundle_sha256"]:
            raise StateConflict("custody reference does not match bundle digest")
        release = bundle_release(conn, artifact_row["bundle_sha256"], disclose_actor=trusted)
    except StateConflict:
        raise
    except sqlite3.Error as exc:
        raise StateConflict(
            f"review input producer artifact {commit_sha} reference is unavailable") from exc
    if release is not None:
        released_at = release.get("released_at")
        raise StateConflict(
            f"review input producer artifact {commit_sha} was released at {released_at}; "
            "released references are not accepted")
    return {
        "tree_sha": artifact_row["tree_sha"],
        "closure_sha256": embedded if custody_label == PLATFORM_CUSTODY_LABEL else None,
        "retained_ref": artifact_row["retained_ref"],
        "custody": custody_label,
    }


def _read_platform_parents(project_id: str, commits: list[str]) -> dict[str, list[str]]:
    """Read commit parent edges from the project's platform repository, best effort.

    Base discovery remains a State metadata read: if the repository or one
    commit is unavailable, the caller falls back to the recorded custody base
    edge/empty list rather than failing the whole listing.
    """
    parents: dict[str, list[str]] = {}
    if not commits:
        return parents
    repo = custody.project_repo_path(project_id)
    if not repo.is_dir():
        return parents
    try:
        with custody.shared_repo_lock(repo):
            for commit_sha in commits:
                result = closed_git.run(
                    repo, "rev-list", "--parents", "-n", "1", commit_sha, timeout=60)
                if result.returncode != 0:
                    continue
                fields = result.stdout.strip().split()
                if not fields or fields[0] != commit_sha:
                    continue
                if all(_COMMIT_RE.fullmatch(value) for value in fields[1:]):
                    parents[commit_sha] = fields[1:]
    except (OSError, RuntimeError, StateConflict, subprocess.SubprocessError):
        return parents
    return parents


def project_bases(store, project_id: str, limit: int = _MAX_RETURNED_BASES) -> dict:
    """The requesting project's newest present custody commits (at most 40)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_RETURNED_BASES:
        raise StateConflict(f"bundle_bases limit must be an integer between 1 and {_MAX_RETURNED_BASES}")
    if not isinstance(project_id, str) or not project_id:
        raise StateConflict("State project id must be a non-empty string")
    with store.transaction() as conn:
        store._project(conn, project_id)
        rows = [dict(row) for row in conn.execute(
            "SELECT commit_sha, tree_sha, created_at, base_commit_sha "
            "FROM state_git_custody WHERE project_id=? AND state='present' "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?", (project_id, limit))]
    parents_by_commit = _read_platform_parents(
        project_id, [row["commit_sha"] for row in rows]) if rows else {}
    entries = []
    for row in rows:
        parents = parents_by_commit.get(row["commit_sha"])
        if parents is None:
            parents = [row["base_commit_sha"]] if row["base_commit_sha"] else []
        entries.append({
            "commit_sha": row["commit_sha"],
            "tree_sha": row["tree_sha"],
            "created_at": row["created_at"],
            "parents": parents,
            "base_commit_sha": row["base_commit_sha"],
        })
    return {"project_id": project_id, "bases": entries}
