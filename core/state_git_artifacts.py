"""Self-contained Git bundles retained with immutable State lineage.

The State database is the only carrier of future bundles: ``bundle_bytes`` holds
the one authoritative normalized full pack and ``retained_ref`` is the typed
reference ``state-db:git-bundle:sha256:<bundle_sha256>``. Historical rows keep
their absolute report-store path untouched. Neither run cleanup nor Git GC owns
these bytes.

Release. Retention is the default and a RECORDED release is the only door
(``release_bundles``, operator tool ``tools/release_bundle_store.py``). The
policy is ``RELEASE_RULE``: these bytes have no LIVE consumer any more - an
acceptance receipt, an in-flight attempt, an unretired protected reference, an
open worktree base, or a base request that can still take effect. It is
deliberately NOT "nothing names the commit": every historical identity row
(attempt, observation, evidence, unprotected history link, event) keeps naming
it after the bytes are gone, so a rule written that way releases nothing at
all. An acceptance receipt is a live consumer only while the receipt itself is
younger than the retention window (owner ruling 2026-12-09, option (a): 30
days, the number ``RETENTION_DAYS``, applied where the decision to delete is
taken - ``tools/release_bundle_store.py`` and the daily unit - while a caller
that forgets the argument here keeps the bytes): re-examining accepted work
needs its bytes, but a receipt is not a promise to keep them for the life of
the ledger, and an unbounded one pins every accepted candidate forever.
``retention_days=0`` is NO age bound, this module's own default, and reproduces
the rule before it exactly. Nothing is nulled or rewritten: the
``state_git_artifacts`` row keeps its commit, tree, digest and reference, the
bytes leave the store, and one append-only ``state_git_bundle_releases`` row
says when, by whom, under which rule, and how many bytes - so the ledger can
subtract them and a reader can
tell "released" from "missing". ``state_git_bundle_custody`` is the read-side
view of that partition. The bytes are released from the LEDGER at once; the
file only returns the space after a compaction (``PRAGMA auto_vacuum`` is 0 and
the release forces ``PRAGMA secure_delete=OFF`` for its DELETE regardless of
the connection's or the SQLite build's default, so a released payload is not
zeroed either - see the release record and ``tools/release_bundle_store.py``'s
offline procedure).


A producer may supply a broad bundle (for example ``--all``). The supplied bytes
are authenticated against the producer's declared SHA-256 and then normalized,
in an owned temporary bare repository, into a candidate-only bundle: one fixed
ref and a freshly generated full pack of exactly the candidate's reachable
commits, trees and blobs. The retained digest (``bundle_sha256``) describes the
normalized bytes; the producer's original digest stays only in its report.

Storage of the bytes. A row written by ``store_candidate`` keeps all its
columns but an empty ``bundle_bytes`` (X''); the exact bytes live once, keyed by
``bundle_sha256``, in the immutable ``state_git_bundle_store``: either a ``raw``
keyframe, or a ``zstd-prefix`` delta compressed with a raw keyframe's bytes as
a raw-content prefix dictionary. Depth is always 1 (a delta's base is a raw
keyframe; the schema refuses anything else). A row with non-empty
``bundle_bytes`` (written before the store, or never migrated) is read as
before. Either way the restored bytes are verified against ``bundle_sha256``
on every read, and any defect in a payload, base or codec field fails closed.

Keyframe selection, encoding and the decode-and-compare exactness check are a
READ-side ``plan_bundle``/``plan_candidate`` step. The report path plans before
it opens its write transaction and hands the verified plan to
``store_candidate``; the write lock is held only for insert-once re-checks and
the INSERT (with a raw-keyframe fallback if the planned base was released).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from core import closed_git
from core.state_bundle_limits import MAX_BUNDLE_BYTES
from core.state_graph import StateConflict, now
from core.state_report_integrity import _read_regular_nofollow

CANDIDATE_REF = "refs/aitelier/candidate"
# Wall-clock guard for ONE Git subprocess while a candidate REPORT is imported
# and normalized. It ends a Git that hangs; it does not judge the candidate, so
# it sits far above any real run.
# Measured 2026-11-12 (Git 2.47.3, a core to itself, a 116.8 MiB bundle carrying
# 1.05 GB of blobs): the normalizing pack-objects needs 109 s of CPU, which at
# the same cost per MiB (about 0.93 s/MiB) is about 480 s for a bundle at
# MAX_BUNDLE_BYTES (640 MiB). The 1800 s guard still holds: it stays roughly 3x
# above that single-step cost, leaving room for a slower host or a longer blob
# history before a hung Git is ended. The former fixed 120 s refused that
# candidate whenever the host was 10% slower.
# Materialization is not under this guard and keeps 120 s per step: it runs
# inside the deployment admission fence and, for the fetch into the project's
# repository, that repository's lock.
GIT_TIMEOUT_SEC = 1800
GIT_TIMEOUT_ENV = "AITELIER_STATE_GIT_TIMEOUT_SEC"
MATERIALIZE_GIT_TIMEOUT_SEC = 120


def _git_timeout():
    try:
        seconds = float(os.environ.get(GIT_TIMEOUT_ENV, ""))
    except ValueError:
        return GIT_TIMEOUT_SEC
    # subprocess cannot wait for inf or 1e300; a value like that is no budget.
    return seconds if 0 < seconds <= 86400 else GIT_TIMEOUT_SEC


def _unavailable(what, exc, budget):
    """A Git step that could not run or outlived its budget says nothing about
    the candidate. For a candidate report (``budget`` given) the refusal names
    the budget and what the caller does next."""
    detail = type(exc).__name__
    if budget is not None and isinstance(exc, subprocess.TimeoutExpired):
        detail += (f" after {exc.timeout:g}s ({GIT_TIMEOUT_ENV}); the candidate was not judged, "
                   "retry the identical call")
    return StateConflict(f"Git artifact {what} unavailable: {detail}")


def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0")
    return env


def _git(repo, *args, budget=None):
    """``budget`` is the candidate-report guard in seconds; None is every other path."""
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=budget or MATERIALIZE_GIT_TIMEOUT_SEC, env=_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _unavailable("validation", exc, budget) from exc
    if result.returncode:
        raise StateConflict("Git artifact validation failed: " + result.stderr[-1000:].strip())
    return result.stdout.strip()


def _import_bundle(root, raw, commit, expected_tree=None, budget=None):
    """Import bytes into a fresh bare repo; Git proves completeness and identity."""
    if not raw or len(raw) > MAX_BUNDLE_BYTES:
        raise StateConflict(f"Git bundle must contain 1..{MAX_BUNDLE_BYTES >> 20} MiB of bytes")
    bundle, repo = root / "candidate.bundle", root / "repo.git"
    bundle.write_bytes(raw)
    _git(root, "init", "--bare", str(repo), budget=budget)
    _git(repo, "bundle", "verify", str(bundle), budget=budget)
    _git(repo, "fetch", "--no-tags", str(bundle), commit, budget=budget)
    actual = _git(repo, "rev-parse", "FETCH_HEAD^{commit}", budget=budget)
    tree = _git(repo, "rev-parse", "FETCH_HEAD^{tree}", budget=budget)
    if actual != commit or (expected_tree is not None and tree != expected_tree):
        raise StateConflict(f"expected commit/tree {commit}/{expected_tree}; actual {actual}/{tree}")
    _git(repo, "fsck", "--strict", "--no-reflogs", commit, budget=budget)
    return repo, bundle, tree


def _assert_exact_closure(repo, commit, budget=None):
    """The imported object universe must equal the candidate's reachable objects."""
    present = set(_git(repo, "cat-file", "--batch-all-objects",
                       "--batch-check=%(objectname)", budget=budget).split())
    reachable = {line.split()[0] for line in
                 _git(repo, "rev-list", "--objects", commit, budget=budget).splitlines() if line.strip()}
    if present != reachable:
        raise StateConflict("normalized Git bundle does not equal the candidate object closure")


def _validated_bundle(raw, commit, expected_tree=None, destination=None, exact=False, budget=None):
    """Git proves completeness in an empty repo before destination mutation."""
    with tempfile.TemporaryDirectory(prefix="state-git-artifact-") as directory:
        repo, bundle, tree = _import_bundle(Path(directory), raw, commit, expected_tree, budget)
        if exact:
            _assert_exact_closure(repo, commit, budget)
        if destination is not None:
            ref = "refs/aitelier/artifacts/" + commit
            try:
                with closed_git.repo_lock(destination):
                    # A literal local bundle is not a named remote. Reject URL
                    # rewriting before the closed transport consumes its path.
                    if any(k.startswith("url.") and k.endswith((".insteadof", ".pushinsteadof"))
                           for k, _ in closed_git.config_list(destination)):
                        raise closed_git.GitRefused("bundle destination config rewrites transport URLs")
                    closed_git.transport(destination, "fetch", "--no-tags", "--no-recurse-submodules",
                        "--no-auto-gc", "--", str(bundle), commit + ":" + ref,
                        profile=("file", ("protocol.file.allow=always",)), timeout=120)
                    actual = closed_git.out(destination, "rev-parse", ref + "^{commit}")
                    actual_tree = closed_git.out(destination, "rev-parse", ref + "^{tree}")
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise StateConflict("Git artifact destination import refused: " + type(exc).__name__) from exc
            if actual != commit or actual_tree != tree:
                raise StateConflict(f"expected commit/tree {commit}/{tree}; actual {actual}/{actual_tree}")
        return tree


def _normalized_bundle(repo, root, commit, budget):
    """Write a candidate-only v2 bundle. A hand-built header plus a pack from
    ``pack-objects --revs`` of the single commit (no reuse of the producer's
    objects or deltas, one thread, pinned window/depth) keeps unrelated packed
    objects out and makes the bytes independent of the producer's pack layout.
    Output is stable for one Git version; cross-version identity is not promised."""
    pack = root / "candidate.pack"
    try:
        with open(pack, "wb") as out:
            result = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-C", str(repo), "pack-objects",
                 "--revs", "--stdout", "--no-reuse-delta", "--no-reuse-object",
                 "--threads=1", "--window=10", "--depth=50", "--compression=6",
                 "--delta-base-offset", "-q"],
                input=(commit + "\n").encode(), stdout=out, stderr=subprocess.PIPE,
                timeout=budget, env=_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _unavailable("normalization", exc, budget) from exc
    if result.returncode:
        raise StateConflict("Git artifact normalization failed: "
                            + result.stderr[-1000:].decode(errors="replace").strip())
    header = f"# v2 git bundle\n{commit} {CANDIDATE_REF}\n\n".encode()
    return header + pack.read_bytes()


STATE_DB_PREFIX = "state-db:"
_TYPED_REF = re.compile(r"state-db:git-bundle:sha256:([0-9a-f]{64})")


def typed_ref(bundle_sha256):
    """The self-authenticating State DB reference for a normalized bundle digest."""
    return "state-db:git-bundle:sha256:" + bundle_sha256


def git_custody(retained_ref):
    """Pure classifier: ``(custody, legacy_cas_path, embedded_digest)``.

    ``legacy_db_plus_cas_path`` labels the SHAPE of the stored reference - an
    absolute path - never that a file exists there. The legacy CAS copy it names
    may be gone (released, or never restored with the row), so ``legacy_cas_path``
    is a HISTORICAL location and not a live custody promise: never open it as
    custody, and ask the release ledger (``bundle_release``) whether the bytes are
    still held.

    ``state-db:`` is a reserved namespace; a malformed value there fails closed
    and is never reclassified as legacy/unrecognized. The error never echoes the
    stored reference."""
    if isinstance(retained_ref, str) and retained_ref.startswith(STATE_DB_PREFIX):
        match = _TYPED_REF.fullmatch(retained_ref)
        if match is None:
            raise StateConflict("malformed state-db custody reference")
        return "state_db_fullpack", None, match.group(1)
    if isinstance(retained_ref, str) and retained_ref.startswith("state-git:"):
        from core import state_git_custody as custody
        return "platform_git_repo", None, custody.parse_closure_ref(retained_ref)
    if isinstance(retained_ref, str) and os.path.isabs(retained_ref):
        return "legacy_db_plus_cas_path", retained_ref, None
    return "unrecognized", None, None


def custody_metadata(row, release=None, *, disclose_actor=True):
    """Metadata-only view of a state_git_artifacts row (no bytes): the four
    stored columns plus derived ``custody``, ``legacy_cas_path`` and
    ``released``. A valid typed reference must carry the row's own digest column.

    ``custody`` labels the DECLARED shape of the row's stored reference, never
    that a file exists; ``legacy_cas_path`` is therefore a HISTORICAL location
    and not a live custody promise - the legacy CAS file may no longer exist, so
    never open it as custody. Only ``custody`` plus the release answer below
    separates bytes State still holds from a released digest.

    ``release`` is the ``state_git_bundle_releases`` row for this digest, when
    the caller has one (``bundle_release(conn, digest)``); it is the only thing
    that can tell a RELEASED candidate from one whose bytes are still held, and
    it is metadata only - answering it reads no payload. Without it the custody
    is what the row itself declares, exactly as before.

    ``disclose_actor`` decides whether the release answers WHO retired the
    bytes. The actor is a private fact (``core.state_privacy`` projects the
    ledger without it), so an untrusted read answers ``released_at`` and
    ``rule`` only - the same one dict, built here, never a second hand-rolled
    view that could drift from this one.
    """
    artifact = {k: row[k] for k in ("commit_sha", "tree_sha", "bundle_sha256", "retained_ref")}
    custody, legacy_path, embedded = git_custody(artifact["retained_ref"])
    if embedded is not None and embedded != artifact["bundle_sha256"]:
        raise StateConflict("custody reference does not match bundle digest")
    artifact["custody"] = "released" if release is not None else custody
    artifact["legacy_cas_path"] = legacy_path
    keys = ("released_at", "actor", "rule") if disclose_actor else ("released_at", "rule")
    artifact["released"] = None if release is None else {k: release[k] for k in keys}
    return artifact


_IN_FLIGHT = {}  # (commit, producer bundle sha256) -> Future of the retained artifact
_IN_FLIGHT_LOCK = threading.Lock()


def retain_candidate(report_bytes, commit):
    descriptor = json.loads(report_bytes).get("git_bundle")
    if (not isinstance(descriptor, dict) or set(descriptor) != {"path", "sha256"}
            or not isinstance(descriptor["path"], str)
            or not Path(descriptor["path"]).is_absolute()
            or not isinstance(descriptor["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", descriptor["sha256"])):
        raise StateConflict("git-sha1 candidate requires git_bundle with absolute local path and sha256")
    path = Path(descriptor["path"])
    # Producer input: bounded regular/nofollow read, authenticated by its declared digest.
    raw = _read_regular_nofollow(path, max_bytes=MAX_BUNDLE_BYTES)
    input_sha = hashlib.sha256(raw).hexdigest()
    if input_sha != descriptor["sha256"]:
        raise StateConflict(f"expected bundle {descriptor['sha256']}; actual {input_sha}")
    # An identical report arriving while this one is being normalized waits for
    # its result instead of starting another: a caller whose own timeout fired
    # resends the same call, and one normalization costs minutes of CPU and
    # several hundred MiB.
    key = (commit, input_sha)
    with _IN_FLIGHT_LOCK:
        running = _IN_FLIGHT.get(key)
        if running is None:
            mine = _IN_FLIGHT[key] = Future()
    if running is not None:
        del raw
        return running.result()
    try:
        artifact = _normalize_candidate(raw, input_sha, commit)
        mine.set_result(artifact)
        return artifact
    except BaseException as exc:
        mine.set_exception(exc)
        raise
    finally:
        with _IN_FLIGHT_LOCK:
            del _IN_FLIGHT[key]


def _normalize_candidate(raw, input_sha, commit):
    with tempfile.TemporaryDirectory(prefix="state-git-candidate-") as directory:
        root, budget = Path(directory), _git_timeout()
        repo, _, tree = _import_bundle(root, raw, commit, budget=budget)
        normalized = _normalized_bundle(repo, root, commit, budget)
        if len(normalized) > MAX_BUNDLE_BYTES:
            raise StateConflict(f"normalized Git bundle exceeds {MAX_BUNDLE_BYTES >> 20} MiB")
        # Independent empty-repo proof of the normalized bytes before retention.
        if _validated_bundle(normalized, commit, tree, exact=True, budget=budget) != tree:
            raise StateConflict("normalized Git bundle changed the candidate tree")
        digest = hashlib.sha256(normalized).hexdigest()
    # The State DB BLOB is the only retained copy: no second bundle file is
    # written to the report store.
    return {"commit_sha": commit, "tree_sha": tree, "bundle_sha256": digest,
            "retained_ref": typed_ref(digest), "bundle_bytes": normalized,
            "input_bundle_sha256": input_sha}


BUNDLE_STORE = "state_git_bundle_store"
# A new bundle becomes a raw keyframe when its delta would exceed this share of
# its raw size.
# MEASURED, not assumed: on 2026-12-11 the two newest wuxia-myth candidate
# bundles measured payload/raw = 0.3617 (base c04bbb8e..., commit 792b5f07,
# 510,654,319 B -> target 46518bfe..., commit 870be6d1, 510,660,994 B: payload
# 184,720,613 B) and 0.3641 against an older 510 MB keyframe (30d75966...,
# commit 35f69c6a), and both payloads restored their raw bytes EXACTLY through
# this module's own decode_delta. That band sat ABOVE the 0.35 bound shipped
# then: the day's only stored delta of that size class measured 0.348 (payload
# 177,688,828 B of raw 510,578,445 B), a 0.002 near miss, and the other 17 rows
# of the class became full raw keyframes even though the encode had already been
# paid. At the measured fraction a delta stores 184.7 MB instead of 510.7 MB --
# 2.8x smaller -- as the former 0.25 did not for its own band (every candidate
# of that class was then stored as a full 451-465 MB raw keyframe).
#
# The margin over the band is sized by drift, not taste: the band itself moves
# (a 2026-12-05 keyframe measures 0.3736 against the 2026-12-11 candidate, about
# +0.002/day, and the recorded band went from 0.259082-0.308700 to 0.36 within
# two weeks), so a bound just above today's band is crossed by the next shift;
# 0.6 leaves ~1.6x over the newest measurement. The trade is that a delta can
# never serve as a base, so fewer keyframes means fewer bases: a candidate that
# drifts past this bound becomes a keyframe, which KEYFRAME_MAX_DEPENDENTS also
# forces every 200 deltas. To re-measure: take a stored raw keyframe and a
# successor candidate, call encode_delta(keyframe, successor), and compare
# len(payload) / len(successor).
DELTA_MAX_FRACTION = 0.6
KEYFRAME_MAX_DEPENDENTS = 200
# Keyframes tried per new bundle: the most recent ones of comparable size
# (within 2x either way). Different repositories' candidates interleave, and a
# delta against another repository's keyframe is never useful.
KEYFRAME_CANDIDATES = 2
# Covers a dictionary of MAX_BUNDLE_BYTES plus a target of MAX_BUNDLE_BYTES (2**31 at 640 MiB).
# Frames written with a smaller window (28) still decode: the decoder only caps it.
_WINDOW_LOG = (2 * MAX_BUNDLE_BYTES - 1).bit_length()


def _zstd():
    try:
        import zstandard
    except ImportError as exc:
        raise StateConflict("Git bundle store codec unavailable: zstandard is not installed") from exc
    return zstandard


def _prefix_dict(zstd, base):
    """The raw-content prefix dictionary zstd indexes for ``base``.

    ``base`` is either those bytes or a dictionary already built from them, which
    is returned unchanged: building one COPIES and indexes the whole base (444 MiB
    of resident memory for a 465 MB keyframe, measured), zstd keeps that copy and
    not the bytes it was handed, and a plan that encodes and then decodes has no
    reason to pay for it twice."""
    if isinstance(base, zstd.ZstdCompressionDict):
        return base
    return zstd.ZstdCompressionDict(base, dict_type=zstd.DICT_TYPE_RAWCONTENT)


def _compression_params(zstd, base_size):
    """Encoder parameters for a dictionary of ``base_size`` bytes.

    The match tables must cover the whole dictionary: the level presets index
    only a few MiB of it and find almost nothing in an 80 MB base, so the hash
    and chain sizes follow the base's size explicitly."""
    log = max(17, min(27, base_size.bit_length() - 1))
    return zstd.ZstdCompressionParameters(
        window_log=_WINDOW_LOG, hash_log=log, chain_log=log, search_log=4, min_match=5,
        strategy=zstd.STRATEGY_LAZY2, write_checksum=True, write_content_size=True)


def _encode_delta(zstd, dictionary, base_size, raw):
    """The one-shot frame of ``raw`` against an already built ``dictionary``."""
    return zstd.ZstdCompressor(
        dict_data=dictionary, compression_params=_compression_params(zstd, base_size)).compress(raw)


def _decode_delta(zstd, dictionary, payload, raw_size):
    """One frame of exactly ``raw_size`` bytes from ``dictionary``; StateConflict otherwise."""
    try:
        if zstd.frame_content_size(payload) != raw_size:
            raise StateConflict("Git bundle store delta declares a different size")
        # One frame, nothing after it (allow_extra_data=False raises otherwise).
        data = zstd.ZstdDecompressor(dict_data=dictionary,
                                     max_window_size=1 << _WINDOW_LOG).decompress(
            payload, max_output_size=raw_size, allow_extra_data=False)
    except zstd.ZstdError as exc:
        raise StateConflict("Git bundle store delta does not decode: " + str(exc)[:200]) from exc
    if len(data) != raw_size:
        raise StateConflict("Git bundle store delta decodes to a different size")
    return data


def encode_delta(base, raw, base_size=None):
    """zstd frame of ``raw`` using ``base`` as a raw-content prefix dictionary.

    ``base`` is those bytes, or the dictionary ``_prefix_dict`` already built
    from them - the shape a plan passes, because that one dictionary is what it
    decoded with as well. ``base_size`` is the length of those bytes and is only
    needed when ``base`` is the dictionary (it sizes the match tables)."""
    zstd = _zstd()
    return _encode_delta(zstd, _prefix_dict(zstd, base),
                         len(base) if base_size is None else base_size, raw)


def decode_delta(base, payload, raw_size):
    """Inverse of ``encode_delta``; refuses anything but one frame of ``raw_size`` bytes.

    ``base`` takes the same two shapes as ``encode_delta``'s."""
    zstd = _zstd()
    return _decode_delta(zstd, _prefix_dict(zstd, base), payload, raw_size)


_STORE_COLUMNS = "bundle_sha256,codec,base_sha256,raw_size,payload"


def _store_entry(conn, digest):
    # CAST: a payload damaged into another storage class is read as bytes and
    # then refused by the digest checks, never raised as a decoding error.
    row = conn.execute("SELECT bundle_sha256,codec,base_sha256,raw_size,CAST(payload AS BLOB) "
                       f"FROM {BUNDLE_STORE} WHERE bundle_sha256=?", (digest,)).fetchone()
    return None if row is None else tuple(row)


def _keyframe_bytes(entry, digest):
    """A verified raw keyframe's bytes, or StateConflict."""
    if entry is None:
        raise StateConflict("Git bundle store delta base is missing")
    key, codec, base, size, payload = entry
    if key != digest or codec != "raw" or base is not None:
        raise StateConflict("Git bundle store delta base is not a raw keyframe")
    payload = bytes(payload)
    if len(payload) != size or hashlib.sha256(payload).hexdigest() != digest:
        raise StateConflict("Git bundle store delta base does not match its digest")
    return payload


def load_stored_bundle(conn, digest):
    """The exact bytes stored under ``digest``, verified; StateConflict on any defect.

    A digest State RELEASED is not a missing one: the release record is read and
    the refusal names it (when, who, under which rule), so a caller can never
    mistake a deliberate retirement for corruption or a hole."""
    entry = _store_entry(conn, digest)
    if entry is None:
        released = bundle_release(conn, digest)
        if released is not None:
            raise StateConflict(_released_refusal(digest, released))
        retired = bundle_retirement(conn, digest)
        if retired is not None:
            raise StateConflict(
                f"Git bundle {digest} left the old bundle store {retired['retired_at']}; commit "
                f"{retired['commit_sha']} is held by platform custody of project(s) "
                f"{retired['custody_projects']}")
        raise StateConflict("Git bundle store has no bytes for this digest")
    key, codec, base_digest, size, payload = entry
    if key != digest or not isinstance(size, int) or not 0 < size <= MAX_BUNDLE_BYTES \
            or not isinstance(payload, (bytes, bytearray)):
        raise StateConflict("Git bundle store row is malformed")
    if codec == "raw" and base_digest is None:
        data = bytes(payload)
    elif codec == "zstd-prefix" and isinstance(base_digest, str) and base_digest != digest:
        base = _keyframe_bytes(_store_entry(conn, base_digest), base_digest)
        data = decode_delta(base, bytes(payload), size)
    else:
        raise StateConflict("Git bundle store row has an unknown codec or base")
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise StateConflict("Git bundle store bytes do not match their digest")
    return data


def retained_bundle_bytes(conn, artifact):
    """The bytes a ``state_git_artifacts`` row retains, NOT yet digest-checked.

    Non-empty ``bundle_bytes`` are returned as stored (legacy and unmigrated
    rows, unchanged behaviour). Empty bytes are resolved from the store only for
    the custody shapes that keep their bytes in the State DB; an unrecognized
    row keeps today's behaviour (empty bytes, refused by the digest check)."""
    raw = bytes(artifact["bundle_bytes"])
    if raw:
        return raw
    custody, _, _ = git_custody(artifact["retained_ref"])
    if custody not in ("state_db_fullpack", "legacy_db_plus_cas_path"):
        return raw
    return load_stored_bundle(conn, artifact["bundle_sha256"])


@dataclass(frozen=True)
class BundlePlan:
    """The verified result of choosing how to store ONE bundle.

    ``raw`` is the input whose digest was checked, ``payload`` is exactly what
    the INSERT writes, and ``base_*`` describes the keyframe the payload was
    encoded against. A plan is made on a READ connection, before a write
    transaction opens: it holds no lock, and every byte-level check it makes
    (keyframe read, delta encode, decode-and-compare) has already happened when
    the write half runs.
    """

    digest: str
    raw: bytes
    codec: str
    base_sha256: str | None
    payload: bytes
    base_size: int | None = None
    base_payload_size: int | None = None


def _store_shape(conn, digest):
    """The base row's cheap identity check; never reads a payload byte.

    ``length(payload)`` is answered from SQLite's record header, not by walking
    a 266 MB BLOB. A row is immutable under the shipped triggers (it can only
    be deleted after a release record), so matching shape is the whole in-lock
    re-check the planned base needs; the byte-level verification is in the plan.
    """
    row = conn.execute(
        f"SELECT codec,base_sha256,raw_size,length(payload) FROM {BUNDLE_STORE} "
        "WHERE bundle_sha256=?", (digest,)).fetchone()
    return None if row is None else (row[0], row[1], int(row[2]), int(row[3]))


def _keyframe_query():
    return (
        f"SELECT k.bundle_sha256 FROM {BUNDLE_STORE} k WHERE k.codec='raw' "
        "AND k.raw_size BETWEEN ? AND ? AND (SELECT count(*) FROM "
        f"{BUNDLE_STORE} d WHERE d.base_sha256=k.bundle_sha256) < ? "
        "ORDER BY k.rowid DESC LIMIT ?")


# One planning phase at a time. Planning a 465 MB candidate legitimately needs a
# base read, a 444 MiB prefix dictionary, the encoder's match tables and a
# decoded comparison - 2.3 GiB above the caller's own bytes, measured. Planning
# runs in worker threads on a read connection precisely so it stays outside the
# State write lock, which is exactly what would let two plans overlap: this lock
# makes the second one BLOCK before it allocates anything instead of stacking a
# second peak on the first. Reentrant, so a plan reached from inside another plan
# on the same thread (``store_bundle``) waits for itself rather than deadlocking.
_PLAN_LOCK = threading.RLock()


def plan_bundle(conn, digest, raw):
    """Choose a raw keyframe or one verified delta, writing NOTHING.

    The most recent raw keyframes of comparable size (within 2x either way)
    with fewer than KEYFRAME_MAX_DEPENDENTS deltas are tried in order. The
    first delta no larger than DELTA_MAX_FRACTION that decodes back to exactly
    ``raw`` is planned; otherwise ``raw`` itself becomes a new keyframe. This
    is the whole CPU-heavy half of retention and it runs on ``conn`` with no
    write lock held. ``apply_bundle_plan`` performs the INSERT later.

    That heavy half is SERIALIZED by ``_PLAN_LOCK``: one plan of a 465 MB
    candidate holds its base read, its prefix dictionary, the encoder's match
    tables and a full decoded comparison at once. A second plan blocks on the
    module lock BEFORE it allocates any of that, so two candidates planning on
    two worker threads cannot stack two multi-GiB peaks.
    """
    raw = bytes(raw)
    if not raw or len(raw) > MAX_BUNDLE_BYTES or hashlib.sha256(raw).hexdigest() != digest:
        raise StateConflict("Git bundle store input does not match its digest")
    with _PLAN_LOCK:
        return _plan_under_lock(conn, digest, raw)


def _plan_under_lock(conn, digest, raw):
    """``plan_bundle``'s body; the caller holds ``_PLAN_LOCK``."""
    zstd = _zstd()
    existing = _store_entry(conn, digest)
    if existing is not None:
        if load_stored_bundle(conn, digest) != raw:
            raise StateConflict("Git bundle store already holds different bytes for this digest")
        return BundlePlan(digest, raw, existing[1], existing[2], bytes(existing[4]))
    keyframes = conn.execute(
        _keyframe_query(),
        ((len(raw) + 1) // 2, len(raw) * 2, KEYFRAME_MAX_DEPENDENTS, KEYFRAME_CANDIDATES)).fetchall()
    for (base_digest,) in keyframes:
        try:
            entry = _store_entry(conn, base_digest)
            base = _keyframe_bytes(entry, base_digest)
        except StateConflict:
            continue  # a damaged keyframe is never used as a base
        # ONE dictionary for this base, shared by the encode and by the decode that
        # proves it, and dropped before the next base is tried. It is the copy zstd
        # keeps, so the 465 MB read it was built from is dropped here instead of
        # standing beside the encoder's own match tables.
        dictionary = _prefix_dict(zstd, base)
        base_size, base_payload_size = len(base), len(entry[4])
        del entry, base
        payload = encode_delta(dictionary, raw, base_size)
        if len(payload) > len(raw) * DELTA_MAX_FRACTION:
            del dictionary, payload
            continue
        try:
            exact = decode_delta(dictionary, payload, len(raw)) == raw
        except StateConflict:
            exact = False
        if exact:
            return BundlePlan(digest, raw, "zstd-prefix", base_digest, payload,
                              base_size, base_payload_size)
        del dictionary, payload
    return BundlePlan(digest, raw, "raw", None, raw)


def apply_bundle_plan(conn, plan):
    """Insert-once re-checks and the INSERT, with no keyframe read/encode/decode.

    Runs in the caller's write transaction. If the planned base was released or
    changed after planning, the verified raw bytes are stored as a new keyframe
    instead: a delta is never inserted against a base that is no longer there.
    Returns the stored ``(codec, payload_size)``.
    """
    shape = _store_shape(conn, plan.digest)
    if shape is not None:
        if shape == (plan.codec, plan.base_sha256, len(plan.raw), len(plan.payload)):
            return plan.codec, len(plan.payload)
        # Only an unexpected concurrent insert or damage past the immutability
        # triggers reaches this slow path: re-verify against the raw input, and
        # never accept different bytes under the same digest.
        if load_stored_bundle(conn, plan.digest) != plan.raw:
            raise StateConflict("Git bundle store already holds different bytes for this digest")
        return shape[0], shape[3]
    if plan.codec == "zstd-prefix":
        base_shape = _store_shape(conn, plan.base_sha256)
        if (base_shape is None or base_shape[0] != "raw" or base_shape[1] is not None
                or base_shape[2:] != (plan.base_size, plan.base_payload_size)):
            # Released, deleted or damaged between plan and INSERT. The delta's
            # exactness was already proved, but its base may no longer restore;
            # fall back to the same verified bytes as a raw keyframe.
            plan = BundlePlan(plan.digest, plan.raw, "raw", None, plan.raw)
    if plan.codec == "zstd-prefix":
        conn.execute(f"INSERT INTO {BUNDLE_STORE} ({_STORE_COLUMNS},created_at) "
                     "VALUES(?,'zstd-prefix',?,?,?,?)",
                     (plan.digest, plan.base_sha256, len(plan.raw), plan.payload, now()))
        return "zstd-prefix", len(plan.payload)
    conn.execute(f"INSERT INTO {BUNDLE_STORE} ({_STORE_COLUMNS},created_at) "
                 "VALUES(?,'raw',NULL,?,?,?)", (plan.digest, len(plan.raw), plan.raw, now()))
    return "raw", len(plan.raw)


def store_bundle(conn, digest, raw):
    """Insert-once: ensure the store holds ``raw`` under ``digest``.

    Plans on ``conn`` and then applies the plan on the same connection. This is
    the migration/legacy entry point: callers with a write transaction ALREADY
    open must use ``plan_bundle`` on a read connection and pass that plan to
    ``apply_bundle_plan`` (or to ``store_candidate``), so the keyframe read,
    encode and decode stay outside the write lock.
    """
    return apply_bundle_plan(conn, plan_bundle(conn, digest, raw))


def _validated_candidate(artifact):
    """The in-memory input checks shared by planning and storing."""
    raw = artifact.get("bundle_bytes")
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise StateConflict("Git artifact bundle bytes are missing")
    raw = bytes(raw)
    digest = artifact.get("bundle_sha256")
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or hashlib.sha256(raw).hexdigest() != digest):
        raise StateConflict("Git artifact bundle bytes do not match bundle digest")
    if artifact.get("retained_ref") != typed_ref(digest):
        raise StateConflict("custody reference does not match bundle digest")
    for key in ("commit_sha", "tree_sha"):
        value = artifact.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise StateConflict(f"Git artifact {key} must be 40 lowercase hex")
    return raw, digest


def plan_candidate(conn, artifact):
    """The read half of ``store_candidate``: call on a read connection FIRST.

    A report path can retain its candidate bytes long before it opens its write
    transaction; planning here moves the measured 1.1 s keyframe read, 6.5-9 s
    encode and 0.3 s verify out of the single global State write lock.
    """
    raw, digest = _validated_candidate(artifact)
    return plan_bundle(conn, digest, raw)


def store_candidate(conn, artifact, plan=None):
    """Store the verified bytes and insert the artifact row, insert-once.

    ``plan`` is ``plan_candidate``'s result from a READ connection. Omitting it
    plans on ``conn`` for direct/legacy callers; the report path must pass one
    so no CPU-heavy work runs inside its write transaction. A failure rolls
    back the whole write transaction, so a stored bundle never exists without
    its artifact row and an artifact row never without its bytes.
    """
    # In-memory checks first; a failure rolls back the whole write transaction.
    raw, digest = _validated_candidate(artifact)
    if plan is None:
        plan = plan_bundle(conn, digest, raw)
    if (not isinstance(plan, BundlePlan) or plan.digest != digest
            or len(plan.raw) != len(raw) or plan.raw != raw):
        raise StateConflict("Git bundle store plan does not describe these bytes")
    old = conn.execute("SELECT tree_sha FROM state_git_artifacts WHERE commit_sha=?",
                       (artifact["commit_sha"],)).fetchone()
    if old:
        # Insert-once: the existing row's bytes and reference stay authoritative.
        if old["tree_sha"] != artifact["tree_sha"]:
            raise StateConflict("retained commit has conflicting tree identity")
        return
    apply_bundle_plan(conn, plan)
    artifact = {**artifact, "bundle_bytes": b""}
    conn.execute("INSERT INTO state_git_artifacts "
                 "(commit_sha,tree_sha,bundle_sha256,retained_ref,bundle_bytes,created_at) "
                 "VALUES(?,?,?,?,?,?)", tuple(artifact[k] for k in (
                     "commit_sha", "tree_sha", "bundle_sha256", "retained_ref", "bundle_bytes")) + (now(),))


def materialize_candidate(store, commit, destination):
    """Return identity for a known external candidate; refuse missing legacy data.

    Four outcomes, not three: present bytes (fetched and verified into
    ``destination``), a legacy candidate with no retained bundle ("needs
    re-attestation"), a candidate whose bytes State RELEASED, and a candidate
    State never held. A released commit is never reported as a missing legacy
    bundle - that message tells the director to re-attest a candidate State
    deliberately retired."""
    with store.transaction() as conn:
        known = conn.execute("SELECT 1 FROM state_attempts WHERE execution_kind='external' "
                             "AND artifact_kind='git-sha1' AND artifact_ref=? LIMIT 1", (commit,)).fetchone()
        artifact = conn.execute("SELECT * FROM state_git_artifacts WHERE commit_sha=?", (commit,)).fetchone()
        if artifact is not None:
            artifact = dict(artifact)
            # A malformed reserved state-db: reference fails closed before any fallback.
            _, _, embedded = git_custody(artifact["retained_ref"])
            # Metadata first: a released digest is answered from its release
            # record, never by attempting a payload read it cannot satisfy.
            released = bundle_release(conn, artifact["bundle_sha256"])
            if released is not None:
                raise StateConflict(f"expected Git artifact {commit}, bundle {artifact['bundle_sha256']}; "
                                    f"actual {_released_refusal(artifact['bundle_sha256'], released)}")
            # An unassigned legacy artifact (no owning attempt row and no
            # custody row anywhere) is not materializable by any project: it is
            # refused in the same uniform missing class as an absent commit.
            owner = conn.execute(
                "SELECT 1 FROM state_attempts WHERE artifact_ref=? LIMIT 1",
                (commit,)).fetchone()
            if owner is None:
                try:
                    custody_row = conn.execute(
                        "SELECT 1 FROM state_git_custody WHERE commit_sha=? LIMIT 1",
                        (commit,)).fetchone()
                except sqlite3.Error:
                    custody_row = None
                if custody_row is None:
                    raise StateConflict(f"expected Git artifact {commit}; actual None")
            try:
                raw = retained_bundle_bytes(conn, artifact)
            except StateConflict as exc:
                raise StateConflict(f"expected Git artifact {commit}, bundle {artifact['bundle_sha256']}; "
                                    f"actual {exc}") from exc
    if artifact is None:
        if known:
            raise StateConflict(f"expected Git artifact {commit}; actual durable bundle missing (legacy candidates need re-attestation)")
        return None
    del artifact["bundle_bytes"]
    actual = hashlib.sha256(raw).hexdigest()
    if actual != artifact["bundle_sha256"]:
        raise StateConflict(f"expected Git artifact {commit}, bundle {artifact['bundle_sha256']}; actual {actual}")
    if embedded is not None and embedded != actual:
        raise StateConflict("custody reference does not match bundle digest")
    if not destination:
        raise StateConflict(f"expected Git artifact {commit}; actual source repository missing")
    _validated_bundle(raw, commit, artifact["tree_sha"], destination)
    return artifact


# --------------------------------------------------------------- release path
#
# The owner's ruling (2026-11-20): a retained bundle may leave the ledger when
# THESE BYTES HAVE NO LIVE CONSUMER ANY MORE - not when nothing names the commit.
# Every historical identity row (attempt, observation, evidence, unprotected
# history link, event payload) keeps naming the commit after a release; a rule
# written as "no reference anywhere" would select nothing at all. The five live
# classes are the ones that can still ASK State for the bytes, and each is one
# NOT EXISTS in the one deciding statement below.
#
# @2 bounds the FIRST of those classes (owner ruling 2026-12-09, option (a)): an
# acceptance receipt pins a bundle's bytes for 30 days and no longer. The other
# four classes keep their @1 predicates unchanged. ``retention_days=0`` means NO
# age bound, so the same statement run with 0 selects exactly what @1 selected -
# the ledger can therefore say which window decided a row and a database can be
# re-judged under either.

RELEASE_RULE = "no-live-consumer@2"
# How long an acceptance receipt pins a bundle's bytes before they have no live
# consumer any more (owner ruling 2026-12-09, option (a)). The number lives here
# once and is applied where the decision to delete is taken - the operator tool's
# default and the daily unit - because the functions below keep 0 (no age bound)
# as their own default on purpose: this module deletes bytes, so an argument
# somebody forgot must fall back to keeping them rather than to the ruling.
RETENTION_DAYS = 30
RELEASE_TABLE = "state_git_bundle_releases"
RETIREMENT_TABLE = "state_git_bundle_retirements"
RETIREMENT_COLUMNS = ("bundle_sha256", "commit_sha", "custody_projects", "codec", "base_sha256",
                      "raw_size", "payload_bytes", "retired_at", "actor", "reason")
CUSTODY_RELEASE_TABLE = "state_git_custody_releases"
CUSTODY_RELEASE_COLUMNS = ("bundle_sha256", "commit_sha", "tree_sha", "released_at", "actor", "rule")
CUSTODY_RELEASE_PUBLIC_COLUMNS = ("bundle_sha256", "commit_sha", "released_at", "rule")
CUSTODY_VIEW = "state_git_bundle_custody"


def recorded_rule(retention_days):
    """The rule label a release under ``retention_days`` records in the ledger.

    The retention window is part of the decision, so it is part of the label: the
    same version string with a different window is a different decision about the
    same bytes, and a row that said only ``no-live-consumer@2`` could not be told
    apart from one taken under another window. ``0`` is this repository's "no age
    bound" convention (``window_days=0``, ``limit=0``) and is recorded as
    ``unbounded`` - never as ``0d``, which reads as "the receipt pinned the bytes
    for zero days", the opposite of what the statement did.

    NOT carried here: ``window_days``, the artifact-age window. It is 0 on every
    shipped path (the operator tool defaults to 0 and no unit sets it), so a
    second suffix would name a decision that has never varied; if some path
    starts setting it, this label has to grow it too, because the argument above
    applies to that window word for word.
    """
    days = _nonnegative(retention_days, "retention_days")
    return RELEASE_RULE + "/retention=" + (f"{days}d" if days else "unbounded")


# The two column sets ``bundle_release`` reads. The full row is the trusted
# reader's; ``RELEASE_PUBLIC_COLUMNS`` is the subset a public read of an OPENED
# project's attempt may answer, and it is the same subset core.state_privacy
# projects from this private ledger. Keeping both here - beside the table they
# name - is what stops a reader from selecting a column the projection refuses
# (which would silently read as "never released").
RELEASE_COLUMNS = ("bundle_sha256", "commit_sha", "codec", "base_sha256", "raw_size",
                   "payload_bytes", "released_at", "actor", "rule")
RELEASE_PUBLIC_COLUMNS = ("bundle_sha256", "commit_sha", "released_at", "rule")

# THE deciding statement. Not a summary of the rule and not a parallel
# reimplementation of the reader's tables: the release function takes its
# digests from here and its facts from the row it selected.
#
# Pinned by tests/unit/test_bundle_release_rule_is_executable_sql.py: this text
# carries the version string of the rule it implements, and that test freezes
# the text's digest. A change to the LIVE-CONSUMER rule must therefore edit
# this constant AND ``RELEASE_RULE`` (a release row records the rule that
# decided it, so a rule that changed silently would make the ledger say
# something false). The C1 coexistence predicate (design section 2.2 / 5.2)
# narrows old-store SELECTION only - a commit whose bytes a present
# ``state_git_custody`` row holds is never an old-store release candidate - so
# the old-store live-consumer rule recorded on a release row stays
# ``no-live-consumer@2/retention=...`` (the new-store rule is ``@3``).
#
# Its FOUR parameters, in this order, are ``(window_days, "-<window_days> days",
# retention_days, "-<retention_days> days")``: the age of the artifact and the
# age of the acceptance receipt. Both pass their days as the days count and as
# the modifier string the statement hands to ``julianday``, so neither can be a
# value only one half of the bound knows about.
RELEASE_RULE_SQL = """
-- no-live-consumer@2: releasable only while no live consumer can still ask for these bytes
SELECT a.commit_sha, a.bundle_sha256, a.created_at AS artifact_created_at,
       s.codec, s.base_sha256, s.raw_size, length(s.payload) AS payload_bytes
FROM state_git_artifacts a
JOIN state_git_bundle_store s ON s.bundle_sha256 = a.bundle_sha256
WHERE (? = 0 OR julianday(a.created_at) < julianday('now', ?))
  -- 1. an acceptance receipt: accepted work is why the ledger exists, and it
  --    pins these bytes only while the receipt ITSELF is younger than the
  --    retention window (owner ruling 2026-12-09, option (a)). The first pair of
  --    retention parameters is ``? = 0``: NO age bound, i.e. the @1 predicate
  --    exactly, so retention_days=0 reproduces no-live-consumer@1's selection.
  AND NOT EXISTS (SELECT 1 FROM state_acceptances c WHERE c.artifact_ref = a.commit_sha
                    AND (? = 0 OR julianday(c.created_at) > julianday('now', ?)))
  -- 2. a NON-TERMINAL attempt: an in-flight candidate can still be relayed
  AND NOT EXISTS (SELECT 1 FROM state_attempts t WHERE t.artifact_ref = a.commit_sha
                    AND t.status IN ('reserved','launching','running','paused','unknown'))
  -- 3. a protected history link that was never retired: "this must not be lost"
  AND NOT EXISTS (SELECT 1 FROM state_history_links h
                    WHERE (h.artifact_ref = a.commit_sha
                           OR (h.kind = 'commit' AND h.ref = a.commit_sha))
                      AND h.protection = 1
                      AND NOT EXISTS (SELECT 1 FROM state_context_run_protection_retirements r
                                        WHERE r.project_id = h.project_id
                                          AND r.reference_id = h.reference_id))
  -- 4. an OPEN worktree base: a tree still exists on this commit
  AND NOT EXISTS (SELECT 1 FROM run_isolation i
                    WHERE i.base_sha = a.commit_sha AND i.released_at IS NULL)
  -- 5. a base request that can still take effect. ``run_isolation_requests`` is
  -- INSERT OR REPLACE per project and is never deleted after the worktree it
  -- asked for is provisioned, so most rows are dead history: a request whose
  -- project already has a worktree AT EXACTLY THIS BASE can never apply again,
  -- and the honoured request is the strongest evidence the commit exists
  -- elsewhere. Measured on the 2026-11-20 snapshot: 661 of 684 rows honoured,
  -- the same 661 under either reading, so the narrower one costs nothing.
  AND NOT EXISTS (SELECT 1 FROM run_isolation_requests q WHERE q.base_sha = a.commit_sha
                    AND NOT EXISTS (SELECT 1 FROM run_isolation h2
                                      WHERE h2.project_id = q.project_id
                                        AND h2.base_sha = q.base_sha))
  -- 6. C1 coexistence precedence (design/state_platform_git_custody.md
  --    sections 2.2 and 5.2): a present state_git_custody row in ANY project
  --    means the commit's bytes live in per-project platform custody and win
  --    over old-store release selection. The old store must never select or
  --    release such a commit; an absent or released custody row keeps the
  --    ordinary no-live-consumer rule above.
  AND NOT EXISTS (SELECT 1 FROM state_git_custody c
                    WHERE c.commit_sha = a.commit_sha AND c.state = 'present')
ORDER BY a.bundle_sha256
"""

# The host's worktree tables (core/db_manager.py). A State-only database has
# none, and their ABSENCE is exactly "no worktree exists, no base was requested".
_HOST_WORKTREE_TABLES = {
    "run_isolation": ("run_id", "project_id", "base_sha", "released_at"),
    "run_isolation_requests": ("project_id", "base_sha"),
}


def _prepare_release_connection(conn) -> None:
    """Make the one deciding statement runnable on a State-only database too.

    A State-only database (``core/state_database.py``) has no ``run_isolation``
    or ``run_isolation_requests``: they are host tables. An empty TEMP
    stand-in of the same name is the exact truth there, and lets ONE statement
    serve both deployments instead of a second, quietly different predicate.

    A TEMP object that already shadows either name is REFUSED: it is a partial
    copy (an untrusted connection carries only the opened projects' rows), and
    judging the store through it would release bytes a live worktree still
    needs.
    """
    for table, columns in _HOST_WORKTREE_TABLES.items():
        empty = ", ".join(f"NULL AS {column}" for column in columns)
        # SQLite stores a TEMP object's SQL without the TEMP and IF NOT EXISTS
        # words, so this is the exact text an earlier call on this connection left.
        substitute = f"CREATE VIEW {table} AS SELECT {empty} WHERE 0"
        host = conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone()
        temp = conn.execute("SELECT type,sql FROM temp.sqlite_master WHERE name=?", (table,)).fetchone()
        if temp is not None:
            if temp[0] != "view" or temp[1] != substitute:
                raise StateConflict(f"refusing to judge the Git bundle store through a TEMP {table}; "
                                    "release on a connection without a projected copy")
            if host is None:
                continue      # our own empty stand-in: absent really does mean absent
            # The host table appeared after an earlier call made the stand-in;
            # a shadowing empty view would now hide real worktree rows.
            conn.execute(f"DROP VIEW temp.{table}")
        if host is None:
            conn.execute(f"CREATE TEMP VIEW {table} AS SELECT {empty} WHERE 0")


def _release_from(conn, table, columns, digest):
    """Read one ledger row; returns (row_or_None, table_was_readable)."""
    try:
        row = conn.execute(
            f"SELECT {','.join(columns)} FROM {table} WHERE bundle_sha256=?",
            (digest,)).fetchone()
    except sqlite3.Error:
        return None, False
    if row is None:
        return None, True
    if isinstance(row, sqlite3.Row):
        return dict(row), True
    return dict(zip(columns, tuple(row), strict=True)), True


def bundle_release(conn, digest, *, disclose_actor=True):
    """The append-only release record for ``digest``, or None. Never reads a byte.

    Reads BOTH release ledgers (the old ``state_git_bundle_releases`` and the
    per-project platform custody ``state_git_custody_releases``) through one
    lookup. A database that predates a ledger has no such table; that is "no
    release was ever recorded there", which is what None means here.

    ``disclose_actor=False`` reads only the four public columns
    (``bundle_sha256``, ``commit_sha``, ``released_at``, ``rule``): the ledger
    stays private, and ``core.state_privacy`` projects exactly those columns.
    The remaining columns - the actor, tree id and size/counter accounting - are
    refused on untrusted connections, so this is the one reader both trust
    levels use instead of a second, quietly different query."""
    old_columns = RELEASE_COLUMNS if disclose_actor else RELEASE_PUBLIC_COLUMNS
    old_row, _ = _release_from(conn, RELEASE_TABLE, old_columns, digest)
    if old_row is not None:
        return old_row
    if disclose_actor:
        new_row, _ = _release_from(conn, CUSTODY_RELEASE_TABLE, CUSTODY_RELEASE_COLUMNS, digest)
        return new_row
    # A public read of the new ledger uses the four-column projection, which
    # core.state_privacy exposes on its own temp name so the ledger table stays
    # refused by its own name on untrusted connections. An unarmed/trusted
    # connection has no such temp table and reads the public columns directly.
    from core.state_privacy import CUSTODY_RELEASE_PUBLIC_PROJECTION
    projected, available = _release_from(conn, CUSTODY_RELEASE_PUBLIC_PROJECTION,
                                         CUSTODY_RELEASE_PUBLIC_COLUMNS, digest)
    if projected is not None or available:
        return projected
    new_row, _ = _release_from(conn, CUSTODY_RELEASE_TABLE, CUSTODY_RELEASE_PUBLIC_COLUMNS, digest)
    return new_row


def bundle_retirement(conn, digest):
    """The append-only M5 retirement record for ``digest``, or None. Never reads a byte.

    Retired is not released: the commit is still present, in the per-project
    platform custody the record names; only the old store's copy is gone. A
    database that predates the ledger has no such table, which reads as None."""
    row, _ = _release_from(conn, RETIREMENT_TABLE, RETIREMENT_COLUMNS, digest)
    return row


def _released_refusal(digest, release):
    """The ONE refusal for bytes State deliberately retired (not missing)."""
    return (f"Git bundle {digest} was released {release['released_at']} by {release['actor']} "
            f"under {release['rule']}; the identity row remains and a new candidate must "
            "supply the bytes again")


def store_totals(conn):
    """``(rows, payload_bytes)`` over the whole store.

    The release's store-wide counter, and in THIS shape - one ungrouped
    aggregate over every row - it is a walk over ROWS, not over bytes:
    ``length(payload)`` is answered from each value's record header, so 18 GB of
    payload costs no payload reads. Measured on this host 2026-11-26 over 2,111
    rows / 18,099,227,730 payload bytes in an 18.52 GB database: 1.48, 1.66 and
    1.76 ms warm, 128.58 ms for the first call on a fresh connection, and
    1.42-2.43 ms for the same aggregate over the plain integer ``raw_size``
    column.

    That optimization does not survive a ``GROUP BY``: grouping this aggregate
    by any key forces every payload byte through the sorter (measured on a
    1,048,576,000-byte fixture: 0.000 s ungrouped, 4.81 and 4.54 s grouped in two
    runs, and 5.50 s grouped with ``length`` pre-projected in a subquery - SQLite
    flattens it away). On the live store that form ran past 85 s once and
    answered "database or disk is full" once - with 16 GB free on / a minute
    later, and this ungrouped function answering in 2 ms on the same database
    minutes earlier - so a grouped payload accounting does not belong on a
    monitoring path.

    What it buys is the ledger's identity: every release row records the totals
    just before and just after its own bytes left, so "store + releases = what
    the store held before" is arithmetic a reader can check instead of a claim."""
    row = conn.execute(f"SELECT count(*), coalesce(sum(length(payload)),0) FROM {BUNDLE_STORE}").fetchone()
    return int(row[0]), int(row[1])


def _nonnegative(value, name, *, allow_none=False):
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise StateConflict(f"{name} must be a non-negative integer")
    return value


def release_plan(conn, *, window_days=0, retention_days=0, limit=None, max_payload_bytes=None):
    """The digests a release under ``RELEASE_RULE`` would take, and what it pins.

    The single place the decision is made: ``release_bundles`` executes THIS
    plan (so a dry run cannot disagree with the release that follows it), and
    the operator tool's projection is this plan's own result set.

    ``retention_days`` is how long an acceptance receipt still pins a bundle's
    bytes; ``0`` is NO age bound and reproduces ``no-live-consumer@1``'s
    selection exactly. The default HERE is 0 on purpose: this module deletes
    bytes, so an argument somebody forgot has to fall back to keeping them, and
    the owner's 30-day ruling is applied where the decision to delete is actually
    taken - ``RETENTION_DAYS``, by the operator tool and the daily unit, which
    record the window they used on every row. A caller that wants the ruling asks
    for it. The result carries both the number and the label (``recorded_rule``)
    the decision had, so a caller reads one, not a guess.

    Order is the execution order and it is load-bearing: every DELTA first, then
    every keyframe. A delta's base is declared ``REFERENCES
    state_git_bundle_store`` and every State connection runs ``PRAGMA
    foreign_keys=ON``, so deleting a keyframe a delta still points at does not
    silently strand the delta - SQLite refuses it. Deltas first makes that
    refusal unreachable, and a keyframe whose own bytes a SURVIVING delta needs
    is reported as ``pinned`` and not selected at all.

    The durable migration marker and the durable maintenance/backup gate both
    pause old-store release: while either row is active this plan selects
    nothing (and reads no store row), carrying the active brake's flag(s) and
    row dict. With no active row or a database that predates the marker/gate
    tables the ordinary selection runs.
    """
    _prepare_release_connection(conn)
    window_days = _nonnegative(window_days, "window_days")
    retention_days = _nonnegative(retention_days, "retention_days")
    limit = _nonnegative(limit, "limit", allow_none=True)
    if max_payload_bytes is not None and _nonnegative(max_payload_bytes, "max_payload_bytes") == 0:
        raise StateConflict("max_payload_bytes must be positive")
    from core import state_git_custody as custody
    from core import state_git_custody_backup as custody_backup
    marker = custody.migration_marker(conn)
    maintenance_gate = custody_backup.maintenance_gate(conn)
    paused_by_migration = bool(marker is not None and marker["active"])
    paused_by_maintenance_gate = bool(
        maintenance_gate is not None and maintenance_gate["active"])
    if paused_by_migration or paused_by_maintenance_gate:
        return {
            "rule": recorded_rule(retention_days), "window_days": window_days,
            "retention_days": retention_days, "limit": limit,
            "max_payload_bytes": max_payload_bytes,
            "rows": 0, "payload_bytes": 0, "raw_size": 0,
            "deltas": 0, "keyframes": 0,
            "digests": [], "selected": [], "pinned": [],
            "eligible_rows": 0, "eligible_payload_bytes": 0,
            "truncated": False,
            "paused_by_migration": paused_by_migration, "migration_marker": marker,
            "paused_by_maintenance_gate": paused_by_maintenance_gate,
            "maintenance_gate": maintenance_gate,
        }
    rows = [dict(row) for row in conn.execute(
        RELEASE_RULE_SQL, (window_days, f"-{window_days} days",
                           retention_days, f"-{retention_days} days"))]
    edges = [(row[0], row[1]) for row in conn.execute(
        f"SELECT base_sha256, bundle_sha256 FROM {BUNDLE_STORE} WHERE codec='zstd-prefix'")]
    eligible = {row["bundle_sha256"] for row in rows}
    # A keyframe whose bytes a delta outside this decision still needs stays.
    pinned = {base for base, digest in edges if base is not None and digest not in eligible}
    by_digest = {row["bundle_sha256"]: row for row in rows}
    releasable = [row for row in sorted(rows, key=lambda r: (r["codec"] != "zstd-prefix",
                                                             r["bundle_sha256"]))
                  if row["bundle_sha256"] not in pinned]
    selected, payload, raw_size = [], 0, 0
    for row in releasable:
        if limit is not None and len(selected) >= limit:
            break
        if selected and max_payload_bytes is not None and payload + row["payload_bytes"] > max_payload_bytes:
            break
        selected.append(row)
        payload += int(row["payload_bytes"])
        raw_size += int(row["raw_size"])
    # A release removes the STORE's copy. A pre-migration row that still holds
    # its own ``bundle_bytes`` would keep the candidate readable through
    # ``retained_bundle_bytes`` while the ledger said "released", so the plan
    # refuses instead of writing a record that is false about the bytes.
    inline = [row["commit_sha"] for row in selected
              if conn.execute("SELECT length(bundle_bytes) FROM state_git_artifacts "
                              "WHERE commit_sha=?", (row["commit_sha"],)).fetchone()[0]]
    if inline:
        raise StateConflict(
            f"{len(inline)} selected artifact(s) still carry their own bundle_bytes "
            f"(first: {inline[0]}); migrate them into the store with "
            "tools/migrate_bundle_store.py before releasing")
    selected_digests = {row["bundle_sha256"] for row in selected}
    # The order guarantee above, checked rather than assumed: a selected
    # keyframe whose delta survives would be refused by the foreign key halfway
    # through the batch.
    stranded = {base for base, digest in edges if digest not in selected_digests and base is not None}
    clash = sorted(digest for digest in selected_digests if digest in stranded)
    if clash:
        raise StateConflict(f"release plan would strand a delta under keyframe(s) {clash}")
    return {
        "rule": recorded_rule(retention_days), "window_days": window_days,
        "retention_days": retention_days, "limit": limit,
        "max_payload_bytes": max_payload_bytes,
        "rows": len(selected), "payload_bytes": payload, "raw_size": raw_size,
        "deltas": sum(1 for row in selected if row["codec"] == "zstd-prefix"),
        "keyframes": sum(1 for row in selected if row["codec"] == "raw"),
        "digests": [row["bundle_sha256"] for row in selected],
        "selected": selected,
        "pinned": [by_digest[digest] for digest in sorted(pinned) if digest in by_digest],
        "eligible_rows": len(rows), "eligible_payload_bytes": sum(int(row["payload_bytes"]) for row in rows),
        "truncated": len(selected) < len(releasable),
        "paused_by_migration": False, "migration_marker": marker,
        "paused_by_maintenance_gate": False, "maintenance_gate": maintenance_gate,
    }


def _secure_delete_mode(conn):
    """The connection's current ``PRAGMA secure_delete`` value: 0, 1 or 2 (FAST)."""
    return int(conn.execute("PRAGMA secure_delete").fetchone()[0])


def _set_secure_delete_mode(conn, mode):
    if mode == 2:
        conn.execute("PRAGMA secure_delete=FAST")
    else:
        conn.execute(f"PRAGMA secure_delete={'ON' if mode else 'OFF'}")


def release_bundles(conn, *, actor, rule=None, window_days=0, retention_days=0, limit=200,
                    max_payload_bytes=MAX_BUNDLE_BYTES, dry_run=False, admin=False):
    """Release the bundles ``release_plan`` selects, in ONE transaction.

    What happens, in order, all inside the caller's (or this call's) write
    transaction:

    1. the plan is computed (``release_plan``, the one deciding statement);
    2. the store-wide ``(rows, payload)`` counters are read;
    3. one ``state_git_bundle_releases`` row per digest is INSERTED - before any
       DELETE, because the narrowed ``state_git_bundle_store_no_delete`` guard
       refuses a delete that no release row names, and because the release must
       be recorded even if the delete never runs. Each row carries the store-wide
       ``rows_before``/``payload_before`` of the instant just before that row left
       and ``rows_after``/``payload_after`` of the instant just after, so the
       records CHAIN: after(k) == before(k+1), the first ``before`` is the store
       before the release and the last ``after`` is the store today;
    4. the digests are DELETED in the plan's order: deltas first, keyframes last;
       the DELETE runs with ``PRAGMA secure_delete=OFF`` on this connection,
       regardless of the connection's or SQLite build's default (some builds
       compile with ``SQLITE_SECURE_DELETE`` so it defaults to ON, which zeroes
       every freed payload page and writes that zeroing to the WAL, making the
       transaction scale with released payload bytes instead of rows removed).
       The caller's setting is restored before this function returns - after
       this call's COMMIT/ROLLBACK when it owns the transaction; a caller-owned
       transaction keeps its setting for whatever it deletes next;
    5. the counters are re-read and compared with what the ledger just claimed
       (``rows_after``/``payload_after``). A batch that does not close is rolled
       back whole, so "released" can never be a smaller number than the bytes
       that actually left.

    ``dry_run=True`` writes nothing and returns the plan; it does not touch the
    secure_delete pragma. Writing needs the
    ADMIN DOOR: the same ``ClaimError('admin_required')`` the rest of State uses
    (``core.state_portfolio.retire_context_run_protection``), so no route, tool
    or future caller can move bytes out of the ledger by accident.

    ``rule`` is DOUBLE ENTRY, not a label the caller chooses: omitted, the row
    records ``recorded_rule(retention_days)``; supplied, it must EQUAL that
    label or the release is refused, so a caller cannot file these bytes under a
    decision the plan did not make (``no-live-consumer@2`` without the window it
    ran under, or a foreign string). A row claiming a decision that was never
    made makes the ledger describe something that did not happen.

    ``actor`` is recorded and is required; there is no anonymous release.

    The durable migration marker or maintenance/backup gate pauses release:
    ``release_plan`` returns no selection with the active brake's pause flag and
    this function therefore writes no ledger row, deletes no store bytes and
    reads no store totals.
    """
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
        raise StateConflict("a release must name its actor")
    recorded = recorded_rule(retention_days)
    if rule is not None and rule != recorded:
        raise StateConflict(f"release records the rule it executes; with retention_days="
                            f"{retention_days} this code executes {recorded}")
    rule = recorded
    if not dry_run and admin is not True:
        from core.state_claims import ClaimError
        raise ClaimError("admin_required", "only an authenticated admin may release retained Git bundle bytes")
    if dry_run:
        plan = release_plan(conn, window_days=window_days, retention_days=retention_days, limit=limit,
                            max_payload_bytes=max_payload_bytes)
        return {**plan, "dry_run": True, "actor": actor,
                "released_rows": 0, "released_payload_bytes": 0, "released_raw_size": 0,
                "rows_before": None, "payload_before": None,
                "rows_after": None, "payload_after": None}
    own = not conn.in_transaction
    if own:
        # Selection and write in ONE write transaction: the rule is judged
        # against the database the deletes will land in, never against a
        # snapshot another writer has already overtaken.
        conn.execute("BEGIN IMMEDIATE")
    previous_secure_delete = None
    try:
        plan = release_plan(conn, window_days=window_days, retention_days=retention_days, limit=limit,
                            max_payload_bytes=max_payload_bytes)
        if not plan["selected"]:
            if own:
                conn.commit()
            return {**plan, "dry_run": False, "actor": actor,
                    "released_rows": 0, "released_payload_bytes": 0, "released_raw_size": 0,
                    "rows_before": None, "payload_before": None,
                    "rows_after": None, "payload_after": None}
        rows_before, payload_before = store_totals(conn)
        released_at = now()
        # Each row is one instant in the ledger: what the store held just before
        # THAT row left, and just after. Consecutive rows therefore chain
        # (after(k) == before(k+1)) across batches as well as inside one, because
        # this call reads the whole store exactly twice - its own ``before`` and
        # its own ``after`` - and the rows in between are arithmetic: nothing in
        # the loops below re-scans the store.
        current_rows, current_payload = rows_before, payload_before
        for row in plan["selected"]:
            payload = int(row["payload_bytes"])
            conn.execute(
                f"INSERT INTO {RELEASE_TABLE}(bundle_sha256,commit_sha,codec,base_sha256,raw_size,"
                "payload_bytes,released_at,actor,rule,rows_before,payload_before,rows_after,payload_after) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["bundle_sha256"], row["commit_sha"], row["codec"], row["base_sha256"],
                 int(row["raw_size"]), payload, released_at, actor, rule,
                 current_rows, current_payload, current_rows - 1, current_payload - payload))
            current_rows -= 1
            current_payload -= payload
        # Force secure deletion OFF for the DELETE no matter what this SQLite
        # build or connection defaults to: with it ON, every freed overflow page
        # is zeroed and flushed to the WAL, so one batch's write lock scales with
        # the bytes released instead of the rows removed. Restore the caller's
        # setting after the delete/commit/rollback below.
        previous_secure_delete = _secure_delete_mode(conn)
        conn.execute("PRAGMA secure_delete=OFF")
        for row in plan["selected"]:
            conn.execute(f"DELETE FROM {BUNDLE_STORE} WHERE bundle_sha256=?", (row["bundle_sha256"],))
        rows_after, payload_after = store_totals(conn)
        if (rows_after, payload_after) != (current_rows, current_payload):
            raise StateConflict(
                f"release accounting does not close: the ledger claims {(current_rows, current_payload)} "
                f"but the store holds {(rows_after, payload_after)}")
        if own:
            conn.commit()
    except BaseException:
        if own:
            conn.rollback()
        raise
    finally:
        if previous_secure_delete is not None:
            _set_secure_delete_mode(conn, previous_secure_delete)
    return {**plan, "dry_run": False, "actor": actor, "released_at": released_at,
            "released_rows": plan["rows"], "released_payload_bytes": plan["payload_bytes"],
            "released_raw_size": plan["raw_size"],
            "rows_before": rows_before, "payload_before": payload_before,
            "rows_after": rows_after, "payload_after": payload_after}
