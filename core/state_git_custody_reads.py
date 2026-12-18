"""Reader side of the default-off per-project platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 3.1, 4, 5.1
items 2-5 and 8.2-8.4.  This module contains only metadata readers and the
incremental materializer:

* ``materialize_project_base`` resolves a base commit for one State project:
  a present same-project ``state_git_custody`` row is authoritative (coexistence
  precedence C1) and the exact custody ref is fetched incrementally from that
  project's platform repository into the destination under the repository's
  shared lock, then commit/tree/closure connectivity are verified in BOTH the
  platform repository and the destination.  A released same-project row,
  missing/corrupt platform objects and an unassigned legacy artifact are
  refused without ever falling back from a present platform row to another
  project or to the old store.
* ``git_artifact_metadata`` answers ``get_attempt.git_artifact`` from metadata
  only (old artifact row, old/new release ledgers and the project-scoped
  effective custody projection), with no Git command and no bundle/object read.
* ``producer_artifact_identity`` resolves reference/closure identity (never
  bundle bytes) for review-input producer references and State attempts.
* ``project_bases`` returns the requesting project's newest present custody
  commits for the project-scoped ``bundle_bases`` State read.

Commits with no same-project ``state_git_custody`` row and no locally owned
legacy artifact (unknown commits and commits with a custody row only in another
project alike) return ``None`` from ``materialize_project_base`` so the caller
keeps today's bound source-repository rev-parse validation and old-store
behavior, identical for foreign and random absent 40-hex commits.  A legacy
artifact owned by an attempt in the requesting project keeps the old-store path
even when another project has a custody row for the same commit.  The feature
flag stays default-off: this reader never creates a custody root or repository.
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
    "resolve_base_plan", "materialize_platform_plan", "materialize_project_base",
    "git_artifact_metadata", "producer_artifact_identity", "project_bases",
]

PLATFORM_CUSTODY_LABEL = "platform_git_repo"
UNIFORM_MISSING_PREFIX = "expected Git artifact"
_MAX_RETURNED_BASES = 40
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")


def _missing_refusal(commit_sha: str) -> StateConflict:
    """The uniform missing refusal for an unassigned legacy artifact.

    It is the same text the legacy source path produces for a random 40-hex
    commit absent from the source repository, so an unassigned artifact is not
    an existence oracle.  The refusal carries no Git command, ref change or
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


def _public_custody_row(conn, project_id: str, commit_sha: str):
    """The project-scoped public effective custody projection of one commit.

    Untrusted connections cannot read ``state_git_custody`` by name; they get
    only this derived temporary projection (see core.state_privacy), filtered
    to opened projects' own attempts.  The returned dict has the two fields
    ``git_artifact_metadata``/``producer_artifact_identity`` need plus a
    synthesized ``state`` derived from the public release time.
    """
    from core import state_privacy
    try:
        row = conn.execute(
            "SELECT project_id, commit_sha, tree_sha, closure_sha256, released_at "
            f"FROM {state_privacy.ARTIFACT_EFFECTIVE_PROJECTION} "
            "WHERE project_id=? AND commit_sha=?",
            (project_id, commit_sha)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    found = dict(row)
    found["state"] = "present" if found.get("released_at") is None else "released"
    return found


def _commit_has_any_custody_row(conn, commit_sha: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM state_git_custody WHERE commit_sha=? LIMIT 1",
            (commit_sha,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _custody_release_row(conn, row: dict, *, disclose_actor: bool = True):
    """The new release-ledger row naming this custody row, metadata only."""
    bundle = row.get("bundle_sha256")
    commit = row.get("commit_sha")
    if disclose_actor:
        table = "state_git_custody_releases"
        columns = "bundle_sha256,commit_sha,released_at,actor,rule"
    else:
        from core import state_privacy
        table = state_privacy.CUSTODY_RELEASE_PUBLIC_PROJECTION
        columns = "bundle_sha256,commit_sha,released_at,rule"
    try:
        if bundle:
            hit = conn.execute(
                f"SELECT {columns} FROM {table} "
                "WHERE bundle_sha256=? OR commit_sha=? ORDER BY released_at DESC LIMIT 1",
                (bundle, commit)).fetchone()
        else:
            hit = conn.execute(
                f"SELECT {columns} FROM {table} "
                "WHERE commit_sha=? ORDER BY released_at DESC LIMIT 1",
                (commit,)).fetchone()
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


def _verify_platform_objects(repo: Path, commit_sha: str, tree_sha: str) -> None:
    """Verify the platform repository itself still holds the full closure.

    Materialization must not rely on the destination being warm: Git fetch of a
    commit the destination already has transfers nothing, so a missing or
    corrupt object in the platform repository would otherwise go unnoticed.
    Runs under the platform repository's shared lock before any destination
    ref change.
    """
    try:
        resolved = closed_git.run(
            repo, "rev-parse", "--verify", "--quiet", commit_sha + "^{commit}", timeout=120)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"commit check failed: {type(exc).__name__}") from exc
    actual = (resolved.stdout or "").strip() if resolved.returncode == 0 else ""
    if actual != commit_sha:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            "commit object is missing or corrupt")
    try:
        tree_result = closed_git.run(
            repo, "rev-parse", "--verify", "--quiet", commit_sha + "^{tree}", timeout=120)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"tree check failed: {type(exc).__name__}") from exc
    actual_tree = (tree_result.stdout or "").strip() if tree_result.returncode == 0 else ""
    if actual_tree != tree_sha:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"tree {actual_tree or 'missing'} differs from recorded {tree_sha}")
    try:
        listing = closed_git.run(
            repo, "rev-list", "--objects", "--missing=print", "--no-object-names",
            commit_sha, timeout=120)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"closure check failed: {type(exc).__name__}") from exc
    if listing.returncode != 0:
        lines = (listing.stderr or listing.stdout or "").strip().splitlines()
        detail = lines[-1][:300] if lines else f"exit {listing.returncode}"
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"closure check failed: {detail}")
    missing = []
    for line in (listing.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("?"):
            missing.append(line[1:].strip())
        elif not _COMMIT_RE.fullmatch(line):
            raise StateConflict(
                f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
                "closure listing is malformed")
    if missing:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform Git custody "
            f"closure is missing {len(missing)} object(s): {missing[0]}")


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


def _destination_ref_target(destination: str, ref: str):
    """Exact object id of a destination ref, or None when the ref is absent."""
    result = closed_git.run(destination, "show-ref", "--verify", "--hash", ref, timeout=120)
    if result.returncode != 0:
        return None
    target = (result.stdout or "").strip()
    return target or None


def _restore_destination_ref(destination: str, ref: str, prior, *, created_target: str) -> None:
    """Restore/keep the destination artifact ref exactly as before a failed fetch.

    An absent prior means only a ref this operation created (pointing at
    ``created_target``) is deleted; a pre-existing ref is restored to its prior
    target and never deleted.
    """
    try:
        current = _destination_ref_target(destination, ref)
        if current == prior:
            return
        if prior is None:
            if current is not None and current == created_target:
                closed_git.run(destination, "update-ref", "-d", ref, current, timeout=120)
        else:
            closed_git.run(destination, "update-ref", ref, prior, timeout=120)
    except Exception:  # noqa: BLE001 - best-effort restore, never mask the refusal
        pass


def _fetch_and_verify(platform_repo: Path, destination: str, commit_sha: str,
                      tree_sha: str) -> None:
    ref = custody.custody_ref(commit_sha)
    destination_ref = "refs/aitelier/artifacts/" + commit_sha
    try:
        with closed_git.repo_lock(destination):
            prior = _destination_ref_target(destination, destination_ref)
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
                _restore_destination_ref(
                    destination, destination_ref, prior, created_target=commit_sha)
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                _restore_destination_ref(
                    destination, destination_ref, prior, created_target=commit_sha)
                raise StateConflict(
                    f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual platform custody "
                    f"materialization failed: {type(exc).__name__}") from exc
    except StateConflict:
        raise
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise StateConflict(
            f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual destination repository "
            f"unavailable: {type(exc).__name__}") from exc


def resolve_base_plan(store, project_id: str, commit_sha: str) -> dict:
    """State-metadata-only base authority classification (no Git/ref/request writes).

    Returns one of:
      * ``{"kind": "platform", "row": ..., "platform_repo": Path}`` - a present
        same-project custody row; the project's platform repository is
        authoritative and may be materialized.
      * ``{"kind": "legacy", ...}`` - no same-project custody row and a genuine
        legacy artifact: an attempt in the requesting project owns it (with or
        without an artifact row, preserving today's "needs re-attestation"
        refusal when the row is missing), or with no custody row anywhere any
        attempt owns it (existing global legacy behavior).  Another project's
        custody row for the same commit does not hide a locally owned legacy
        artifact; the caller keeps the legacy materialize path.
      * ``{"kind": "legacy_unknown", ...}`` - a commit with no same-project
        custody row and no locally owned legacy artifact: no custody row at all
        (unknown), a custody row only in another project (foreign), or a
        foreign/other-project owning attempt.  These fall back to the caller's
        bound source-repository rev-parse validation (or no source check in
        candidate_only), exactly as in a no-custody project, so foreign and
        random absent 40-hex commits are indistinguishable.

    Raises the released refusal for a released same-project row, a malformed
    refusal for a malformed same-project row, and the uniform missing refusal
    for an unassigned legacy artifact with no custody row anywhere (artifact
    row with no owning attempt).  No Git command, ref change or request write
    happens here.
    """
    commit_sha = _commit_sha(commit_sha, "base commit")
    if not isinstance(project_id, str) or not project_id:
        raise StateConflict("State project id must be a non-empty string")
    with store.transaction() as conn:
        row = _custody_row(conn, project_id, commit_sha)
        if row is not None:
            if row["state"] == "released":
                release = _custody_release_row(conn, row, disclose_actor=True)
                raise _released_refusal(commit_sha, row, release)
            if row["state"] != "present":
                raise StateConflict(
                    f"{UNIFORM_MISSING_PREFIX} {commit_sha}; actual custody row state is malformed")
            return {"kind": "platform", "row": row,
                    "platform_repo": _platform_repo_path(conn, project_id, commit_sha)}
        if _commit_has_any_custody_row(conn, commit_sha):
            # A foreign-only custody row must be indistinguishable from a random
            # absent 40-hex commit: only an attempt in the requesting project
            # owns a legacy artifact locally; an owning attempt in the foreign
            # project (e.g. a candidate delivered there) never makes the foreign
            # custody commit locally owned.
            owned_locally = conn.execute(
                "SELECT 1 FROM state_attempts WHERE artifact_ref=? AND project_id=? LIMIT 1",
                (commit_sha, project_id)).fetchone() is not None
            if owned_locally:
                return {"kind": "legacy"}
            return {"kind": "legacy_unknown"}
        artifact = conn.execute(
            "SELECT commit_sha, tree_sha, bundle_sha256, retained_ref "
            "FROM state_git_artifacts WHERE commit_sha=?", (commit_sha,)).fetchone()
        owned = conn.execute(
            "SELECT 1 FROM state_attempts WHERE artifact_ref=? LIMIT 1",
            (commit_sha,)).fetchone() is not None
        if artifact is not None and not owned:
            # An unassigned legacy artifact has no owner and no custody row.
            raise _missing_refusal(commit_sha)
        if artifact is not None or owned:
            return {"kind": "legacy"}
        return {"kind": "legacy_unknown"}


def materialize_platform_plan(store, project_id: str, plan: dict, destination):
    """Materialize the authorized platform-custody base described by ``plan``."""
    row = plan["row"]
    commit_sha = row["commit_sha"]
    platform_repo = plan["platform_repo"]
    _verify_platform_repo(platform_repo, commit_sha)
    destination_path = _destination_repository(destination, commit_sha)
    # Materialization holds the project repository's shared lock for the whole
    # verification, fetch and destination verification (design section 4);
    # GC/repack cannot replace packs under it while other shared readers and
    # intakes still run concurrently.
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
            _verify_platform_objects(platform_repo, commit_sha, row["tree_sha"])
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


def materialize_project_base(store, project_id: str, commit_sha: str, destination):
    """Resolve and materialize one base for ``project_id``.

    Returns ``None`` whenever there is no present same-project custody row to
    materialize: a released same-project row is refused as released and an
    unassigned legacy artifact with no custody row anywhere is refused
    uniformly.  A commit with no same-project custody row and no locally owned
    legacy artifact (unknown or foreign-project custody row/attempt) keeps the
    legacy path so the caller runs bound source-repository rev-parse validation
    (or old-store materialization) exactly as in a no-custody project, while a
    locally owned legacy artifact keeps the old-store path even when a foreign
    custody row exists.  Foreign and random absent 40-hex commits therefore stay
    indistinguishable.
    """
    plan = resolve_base_plan(store, project_id, commit_sha)
    if plan["kind"] != "platform":
        return None
    return materialize_platform_plan(store, project_id, plan, destination)


def git_artifact_metadata(conn, project_id: str, commit_sha: str, *, trusted: bool):
    """Metadata-only ``get_attempt.git_artifact`` answer (no Git/bytes read).

    A present custody row wins over every release-ledger row (C1).  With no
    present custody row, a release row in either ledger answers released.  Actor
    disclosure stays exactly the trusted-vs-public subset built by
    ``custody_metadata``; the untrusted path reads the project-scoped effective
    public projection instead of the private custody table.
    """
    from core.state_git_artifacts import bundle_release, custody_metadata
    if trusted:
        custody_row = _custody_row(conn, project_id, commit_sha)
    else:
        custody_row = _public_custody_row(conn, project_id, commit_sha)
    artifact = conn.execute(
        "SELECT commit_sha,tree_sha,bundle_sha256,retained_ref "
        "FROM state_git_artifacts WHERE commit_sha=?", (commit_sha,)).fetchone()
    if custody_row is not None and custody_row.get("state") == "present":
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
    if custody_row is not None and custody_row.get("state") == "released":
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
    a genuine legacy artifact row.  A typed ``state-git:``/platform reference
    requires a present same-project custody row; a missing custody reference is
    refused.  A missing reference is refused when ``require_reference`` is set
    (external git-sha1 candidates must have a retained identity); legacy
    workflow candidates without an artifact row keep today's reference-integrity
    behavior (returns None).  No bundle/object bytes or Git commands are read.
    """
    commit_sha = _commit_sha(artifact, "producer artifact")
    if trusted:
        custody_row = _custody_row(conn, project_id, commit_sha)
    else:
        custody_row = _public_custody_row(conn, project_id, commit_sha)
    if custody_row is not None:
        if custody_row.get("state") == "released":
            release = _custody_release_row(conn, custody_row, disclose_actor=trusted)
            raise _released_refusal(commit_sha, custody_row, release)
        if custody_row.get("state") != "present":
            raise StateConflict(
                f"review input producer artifact {commit_sha} has an unavailable custody row")
        return {
            "tree_sha": custody_row["tree_sha"],
            "closure_sha256": custody_row["closure_sha256"],
            "retained_ref": custody.closure_ref(custody_row["closure_sha256"]),
            "custody": PLATFORM_CUSTODY_LABEL,
        }
    if trusted and _commit_has_any_custody_row(conn, commit_sha):
        raise StateConflict(
            f"review input producer artifact {commit_sha} has no present custody row in this "
            "project; its custody reference is missing")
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
    except StateConflict:
        raise
    except sqlite3.Error as exc:
        raise StateConflict(
            f"review input producer artifact {commit_sha} reference is unavailable") from exc
    if custody_label == PLATFORM_CUSTODY_LABEL:
        raise StateConflict(
            f"review input producer artifact {commit_sha} custody reference is missing in this project")
    if custody_label not in ("state_db_fullpack", "legacy_db_plus_cas_path"):
        raise StateConflict(
            f"review input producer artifact {commit_sha} reference is missing or unrecognized")
    try:
        release = bundle_release(conn, artifact_row["bundle_sha256"], disclose_actor=trusted)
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
        "closure_sha256": None,
        "retained_ref": artifact_row["retained_ref"],
        "custody": custody_label,
    }


def _read_platform_parents(project_id: str, commits: list[str]) -> dict[str, list[str]]:
    """Read verified commit parent edges from the project's platform repository.

    Base discovery remains a State metadata read: if the repository or one
    commit is unavailable, that commit is absent from the returned mapping so
    the caller can report unavailable metadata (parents null) instead of
    inventing a delta base as a Git parent edge.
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
        verified = parents_by_commit.get(row["commit_sha"])
        entries.append({
            "commit_sha": row["commit_sha"],
            "tree_sha": row["tree_sha"],
            "created_at": row["created_at"],
            "parents": list(verified) if verified is not None else None,
            "parents_available": verified is not None,
            "base_commit_sha": row["base_commit_sha"],
        })
    return {"project_id": project_id, "bases": entries}
