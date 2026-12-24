"""External harness adapter: store observations, never execute remote work.

Custom harnesses/director subagents own their workers and their verifier. This
adapter checks immutable scope, optimistic ordering, source identity and final
quiescence declarations. It does not pretend to inspect a remote process or
certify the honesty of a report. Acceptance itself is shared with SkillFlow.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import re
import time
from urllib.parse import unquote, urlparse

from core.state_graph import StateConflict, StateGraphError, digest, integer, key, now, text
from core import driver_presence
from core import state_report_integrity
from core.drivers import actor_continues
from core.state_attempts import _public, release_bound_claims
from core.state_claims import ClaimError
from core.state_enforcement import enforced
from core.state_report_integrity import (
    retain_report, retain_report_bytes, store_report_blob, validate_external_semantics)

logger = logging.getLogger(__name__)
# A candidate retention must never hold the single State write lock long enough
# to evict another writer's 10 s retry budget. That hold is the WHOLE
# BEGIN..COMMIT window, and the COMMIT dominates it - one fsync of the payload,
# which the code does not size. On one 132 MB raw keyframe the same host
# measured 1.52 s of hold in an arm whose io some avg10 ran 5.6 -> 13.0, and
# 5.34 s / 7.92 s on the same fixture in other arms that day, against a
# 0.46-0.47 s transaction body. The 0.42 s the old 1.0 s band was drawn from is
# one quiet-host reading of that whole window, so it cannot be a band for the
# code's own work; the warning therefore sits at half a waiting writer's
# budget - where one retention starts spending somebody else's retries.
BUNDLE_HOLD_WARN_SEC = 5.0


def _read_terminal_report_bytes(report_ref: str, report_sha256: str) -> bytes:
    """Read, hash-verify and validate terminal report bytes without retaining."""
    parsed = urlparse(report_ref)
    if parsed.scheme:
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise StateConflict(
                "report bytes must be locally inspectable; remote references need a local completed report")
        report_path = Path(unquote(parsed.path))
    else:
        report_path = Path(report_ref)
    if not report_path.is_absolute():
        raise StateConflict("report must use an absolute locally inspectable path")
    report_bytes = state_report_integrity._read_regular_nofollow(report_path)
    if not report_bytes:
        raise StateConflict("local report is empty/interrupted and cannot become evidence")
    if hashlib.sha256(report_bytes).hexdigest() != report_sha256:
        raise StateConflict("local report bytes do not match report SHA-256")
    state_report_integrity._structured_terminal(report_bytes)
    return report_bytes


class ExternalAttempts:
    def __init__(self, attempts, actor: str, driver_id: str | None = None, is_admin: bool = False):
        self.attempts = attempts
        self.store = attempts.store
        self.actor = text(actor, 'authenticated reporter', 300)
        # Recorded as the attempt's owner (P1 leases).
        self.driver_id = driver_id
        self.is_admin = is_admin is True

    def register(self, project_id, node_key, expected_revision, harness, external_id,
                 request_key, instruction='', base_sha=None, preflight=None, claim_id=None, fence=None,
                 prior_account=None):
        identity = {'harness': key(harness, 'harness'),
                    'external_id': text(external_id, 'external execution identity', 500),
                    'reporting_actor': self.actor}
        from core import deployment_quiescence as dq
        with dq.operation_admission_fence():
            return self.attempts._reserve(
                project_id, node_key, expected_revision, None, request_key,
                instruction, external=identity, base_sha=base_sha, preflight=preflight,
                owner_driver_id=self.driver_id, claim_id=claim_id, fence=fence, is_admin=self.is_admin,
                prior_account=prior_account)

    def _authorize_report(self, conn, a, fence) -> bool:
        """Who may append an observation, and with which fence (P3, §7.3 rule 2).

        Returns ``late``: a report on an ABANDONED attempt is recorded (bytes
        are never dropped) but never current. An admin is an ordinary reporter
        here: there is no break-glass reporting path. Rules, in order:
        * an attempt with no owner (legacy, or identity off): the recorded
          reporter continues it, exactly as before;
        * an abandoned attempt: its original reporter (or current owner) may
          still file, with any fence - the row is marked late_after_abandon;
        * an owned, active attempt: the owner driver, and in an enforced
          project with its current fence (``fence_required`` / ``stale_fence``);
          the previous owner after a takeover or handoff gets ``stale_fence``,
          anybody else ``not_attempt_owner``.
        """
        continues = actor_continues(a['reporting_actor'], self.actor)
        owner = a['owner_driver_id']
        if owner is None or self.driver_id is None:
            if not continues:
                raise StateConflict('external observation belongs to a different authenticated reporter')
            if fence is not None and a['owner_fence'] and fence != a['owner_fence']:
                raise ClaimError('stale_fence', f"attempt owner fence is {a['owner_fence']}, not {fence}")
            return a['status'] == 'abandoned'
        if a['status'] == 'abandoned':
            if not continues and owner != self.driver_id:
                raise StateConflict('external observation belongs to a different authenticated reporter')
            return True
        if owner != self.driver_id:
            if continues:
                raise ClaimError('stale_fence', f"attempt {a['attempt_id']} is now owned by driver {owner} "
                                 f"(fence {a['owner_fence']}); your fence is stale", owner_driver_id=owner)
            raise ClaimError('not_attempt_owner', f"attempt belongs to driver {owner}", owner_driver_id=owner)
        if fence is None:
            if enforced(conn, a['project_id']):
                raise ClaimError('fence_required', 'this project enforces claims: pass fence=<owner_fence> '
                                 'with every report', owner_fence=a['owner_fence'])
        elif fence != a['owner_fence']:
            raise ClaimError('stale_fence', f"attempt owner fence is {a['owner_fence']}, not {fence}; reload",
                             owner_fence=a['owner_fence'])
        return False

    def _write_observation_tx(self, conn, *, attempt_id, observation_id,
                              expected_version, context_hash, status, report_ref,
                              report_sha256, quiescent, artifact, artifact_kind,
                              detail, fence, fingerprint, report_bytes,
                              store_candidate_cb=None, state=None):
        """Write one observation inside the caller's write transaction.

        Both the legacy State DB bundle path and the platform Git custody
        finalize hook call this same body, so authorization, immutable/candidate
        preconditions, observation/event rows and artifact coupling are checked
        in the transaction that commits them.  ``store_candidate_cb`` is the
        legacy path's injected bundle-store step; the custody path has already
        inserted its artifact/custody rows in the same transaction before the
        finalize hook runs.
        """
        terminal = status in {'candidate','failed'}
        # The reporter is back: commits with this observation or not at all.
        driver_presence.mark_back(conn, self.driver_id, 'report_external_attempt')
        a = self.attempts._attempt(conn, attempt_id)
        if a['execution_kind'] != 'external':
            raise StateConflict('external reports cannot complete or override a SkillFlow attempt')
        late = self._authorize_report(conn, a, fence)
        if late and quiescent and report_bytes is None:
            raise StateConflict('a quiescence attestation on an abandoned attempt needs its retained report')
        prior = conn.execute('SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?',
                             (attempt_id, observation_id)).fetchone()
        if prior:
            if prior['payload_hash'] != fingerprint:
                raise StateConflict('observation ID was already used with a different payload; append a new correction')
            return {**_public(a), 'observation':dict(prior), 'idempotent':True}
        if context_hash != digest(json.loads(a['context_json'])):
            raise StateConflict('report describes a different frozen goal/contract/dependency context')
        if a['observation_version'] != expected_version:
            raise StateConflict('external observation version changed; reload before appending')
        if a['status'] in {'failed','superseded'}:
            raise StateConflict('this external attempt is terminal; use a new attempt')
        # Once settled, success may only be retracted as a settled failure.
        # The original artifact/report stays immutable; changed code means
        # a new attempt, not a silently edited completion receipt.
        if a['status'] == 'candidate' and status != 'failed':
            raise StateConflict('candidate completion is immutable; record evidence or start a new attempt')
        if status == 'candidate':
            used = conn.execute(
                'SELECT attempt_id,observation_id FROM state_external_observations '
                'WHERE report_sha256=? LIMIT 1', (report_sha256,)).fetchone()
            if used:
                raise StateConflict(
                    'candidate report digest was already bound to an earlier observation; '
                    'produce a fresh report for this candidate')
        current = self.attempts._pins_current(conn, a)
        result_status = 'superseded' if terminal and not current else status
        if late:
            # §4.4: the attempt was abandoned after its lease lapsed. The
            # bytes are kept, the row says late_after_abandon, and the result
            # is superseded: it cannot make the node CANDIDATE or revive the
            # attempt. A finished worker registers its artifact anew.
            result_status = 'superseded'
        version = expected_version + 1
        if report_bytes is not None:
            store_report_blob(conn, report_ref, report_sha256, report_bytes)
        if store_candidate_cb is not None:
            retained = store_candidate_cb(conn)
            if state is not None:
                state['retained'] = retained
        conn.execute('INSERT INTO state_external_observations(attempt_id,observation_id,version,status,resulting_status,'
                     'quiescent,artifact_ref,artifact_kind,report_ref,report_sha256,actor,detail,payload_hash,context_hash,created_at,'
                     'late_after_abandon,fence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (attempt_id,observation_id,version,status,result_status,int(quiescent),artifact,artifact_kind,
                      report_ref,report_sha256,self.actor,detail,fingerprint,context_hash,now(),int(late),fence))
        if late:
            conn.execute('UPDATE state_attempts SET observation_version=?,updated_at=? WHERE attempt_id=?',
                         (version,now(),attempt_id))
            owner_settled = False
            if quiescent and a['owner_fence'] is not None:
                # The original reporter attests the abandoned worker is
                # quiescent: the owner-registry row settles, so the deployment
                # gate stops counting an abandon_kind=unknown attempt as a live
                # external owner. The attempt itself stays abandoned.
                owner_settled = conn.execute(
                    "UPDATE state_external_owners SET status='settled',updated_at=?,settled_at=? "
                    "WHERE attempt_id=? AND status='abandoned'", (now(), now(), attempt_id)).rowcount == 1
            self.store._event(conn, a['project_id'], a['node_key'], 'external_attempt_observed',
                {'attempt_id':attempt_id,'observation_id':observation_id,'version':version,'status':result_status,
                 'reported_status':status,'report_sha256':report_sha256,'quiescent':quiescent,'actor':self.actor,
                 'stale_inputs':not current,'late_after_abandon':True,'fence':fence,
                 'owner_settled':owner_settled})
            updated = self.attempts._attempt(conn, attempt_id)
            row = conn.execute('SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?',
                               (attempt_id,observation_id)).fetchone()
            if state is not None:
                state['committed'] = True
            return {**_public(updated),'observation':dict(row),'idempotent':False,'stale_inputs':not current,
                    'late_after_abandon':True,'owner_settled':owner_settled}
        owner_status = {'running':'active','paused':'paused','unknown':'unknown'}.get(
            result_status, 'settled')
        updated_owner = conn.execute(
            'UPDATE state_external_owners SET status=?,updated_at=?,settled_at=? WHERE attempt_id=?',
            (owner_status, now(), now() if owner_status == 'settled' else None, attempt_id))
        if updated_owner.rowcount != 1:
            raise StateConflict('external attempt has no durable owner registration')
        node = self.store._node(conn, a['project_id'], a['node_key'])
        if result_status != 'candidate' and node['verified_receipt']:
            rec = conn.execute('SELECT attempt_id FROM state_acceptances WHERE receipt_id=?', (node['verified_receipt'],)).fetchone()
            if rec and rec[0] == attempt_id:
                affected = self.store._invalidate(conn, a['project_id'], a['node_key'])
                self.store._event(conn, a['project_id'], a['node_key'], 'acceptance_invalidated',
                    {'reason':'external harness retracted its accepted candidate','attempt_id':attempt_id,'invalidated':affected})
        conn.execute('UPDATE state_attempts SET status=?,observation_version=?,artifact_ref=?,artifact_kind=?,'
                     'terminal_observation_id=?,error=?,updated_at=? WHERE attempt_id=?',
                     (result_status,version,artifact if status=='candidate' else a['artifact_ref'],
                      artifact_kind if status=='candidate' else a['artifact_kind'],
                      observation_id if terminal else a['terminal_observation_id'],
                      detail if status=='failed' else None,now(),attempt_id))
        if result_status == 'candidate':
            latest = conn.execute('SELECT attempt_id FROM state_attempts WHERE project_id=? AND node_key=? ORDER BY seq DESC LIMIT 1',
                                  (a['project_id'],a['node_key'])).fetchone()
            if latest[0] == attempt_id and node['status'] != 'VERIFIED':
                conn.execute("UPDATE state_nodes SET status='CANDIDATE',updated_at=? WHERE project_id=? AND node_key=?",
                             (now(),a['project_id'],a['node_key']))
        self.store._event(conn, a['project_id'], a['node_key'], 'external_attempt_observed',
            {'attempt_id':attempt_id,'observation_id':observation_id,'version':version,'status':result_status,
             'report_sha256':report_sha256,'quiescent':quiescent,'actor':self.actor,'stale_inputs':not current,
             'fence':fence})
        if terminal and a['owner_driver_id']:
            # A settled attempt releases the claims bound to it (design §4.3).
            release_bound_claims(self.store, conn, a, self.actor, result_status)
        updated = self.attempts._attempt(conn, attempt_id)
        row = conn.execute('SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?',
                           (attempt_id,observation_id)).fetchone()
        if state is not None:
            state['committed'] = True
        return {**_public(updated),'observation':dict(row),'idempotent':False,'stale_inputs':not current}

    def _observe_custody_candidate(self, *, attempt_id, observation_id,
                                   expected_version, context_hash, status, report_ref,
                                   report_sha256, quiescent, artifact, artifact_kind,
                                   detail, fence, fingerprint, report_bytes, project_id,
                                   prepared_descriptor=None):
        """Deliver a git-sha1 candidate through platform Git custody (flag on).

        All payload copy/verification/hash/pack work runs in the intake outside
        any SQLite write transaction.  The observation, event, artifact and
        custody rows commit together in the intake's short final transaction
        through ``finalize``; a failure there rolls the final transaction back
        and leaves dead-intake sweep to remove the orphan final ref.
        """
        from core.state_git_custody_writer import (
            deliver_candidate, prepare_descriptor, report_git_bundle)
        if prepared_descriptor is None:
            descriptor = report_git_bundle(report_bytes)
            prepared_descriptor = prepare_descriptor(
                self.store, project_id=project_id, commit_sha=artifact,
                descriptor=descriptor)
        captured = {}

        def finalize(conn, _info):
            captured['result'] = self._write_observation_tx(
                conn, attempt_id=attempt_id, observation_id=observation_id,
                expected_version=expected_version, context_hash=context_hash,
                status=status, report_ref=report_ref, report_sha256=report_sha256,
                quiescent=quiescent, artifact=artifact, artifact_kind=artifact_kind,
                detail=detail, fence=fence, fingerprint=fingerprint,
                report_bytes=report_bytes)

        promotion = deliver_candidate(
            self.store, project_id=project_id, commit_sha=artifact,
            descriptor=prepared_descriptor, finalize=finalize,
            prepared_descriptor=prepared_descriptor)
        result = captured.get('result')
        if result is None:  # pragma: no cover - promote_intake invokes finalize before commit
            raise StateConflict('platform Git custody delivery did not finalize the observation')
        # Retain the authenticated report bytes only after the final custody
        # transaction committed: a refused or rolled-back candidate leaves the
        # persistent report store untouched, and the producer path is never
        # reopened after preflight.
        retain_report_bytes(report_sha256, report_bytes, completed=True)
        hold_ms = float(promotion.get('final_write_seconds', 0.0)) * 1000.0
        level = logging.WARNING if hold_ms >= BUNDLE_HOLD_WARN_SEC * 1000.0 else logging.INFO
        logger.log(level, 'candidate bundle retention hold: bundle_sha256=%s digest=%s '
                          'plan=%s intake_kind=%s hold_ms=%.3f',
                   promotion['closure_sha256'], promotion['closure_sha256'],
                   'custody', promotion['kind'], hold_ms)
        if promotion.get('cleanup_pending'):
            result['cleanup_pending'] = True
            result['cleanup_errors'] = list(promotion.get('cleanup_errors') or [])
            logger.warning('candidate bundle retention cleanup pending: intake=%s errors=%s',
                           promotion.get('intake_id'), promotion.get('cleanup_errors'))
        # Local producer finish bundle: removed only after the custody transaction
        # committed and a fresh read proves candidate + git-sha1 artifact + present
        # platform custody, deriving its path from State's owner driver and attempt
        # id (never the report descriptor). Outside every State write lock; any
        # cleanup or logging failure is a warning and never changes the result.
        try:
            from core import datadir, todo_bundle_cleanup
            cleaned = todo_bundle_cleanup.cleanup_candidate_bundle(
                self.store, attempt_id, home=datadir.aitelier_home())
            if cleaned is not None and cleaned.category == todo_bundle_cleanup.ELIGIBLE:
                if cleaned.deleted:
                    logger.info('finish bundle cleaned after custody commit: path=%s bytes=%d',
                                cleaned.path, cleaned.bytes)
                else:
                    logger.warning('finish bundle cleanup failed: path=%s error=%s',
                                   cleaned.path, cleaned.unlink_error or 'unlink failed')
        except Exception as exc:  # noqa: BLE001 - cleanup must never change the report result
            try:
                logger.warning('finish bundle cleanup skipped: %s', type(exc).__name__)
            except Exception:
                pass
        return result

    def register_relay_handoff(self, project_id, node_key, expected_revision,
                               harness, external_id, request_key, instruction,
                               relay_handoff):
        """Register an external owner against one immutable failed-run relay.

        The State service constructs and validates ``relay_handoff`` from the
        public relay inventory immediately before this call. It lives in the
        attempt's existing frozen context; no second handoff store can drift
        away from the context hash that external observations must report.
        """
        identity = {'harness': key(harness, 'harness'),
                    'external_id': text(external_id, 'external execution identity', 500),
                    'reporting_actor': self.actor}
        from core import deployment_quiescence as dq
        with dq.operation_admission_fence():
            return self.attempts._reserve(
                project_id, node_key, expected_revision, None, request_key,
                instruction, external=identity, relay_handoff=relay_handoff,
                owner_driver_id=self.driver_id)

    @staticmethod
    def _terminal_report(report_ref: str, report_sha256: str) -> tuple[str, bytes]:
        return retain_report(report_ref, report_sha256, completed=True)

    def observe(self, attempt_id, observation_id, expected_version, context_hash,
                status, report_ref, report_sha256, *, quiescent=False,
                artifact=None, artifact_kind=None, detail='', fence=None):
        """Append one explicit harness observation. Never accept a goal here.

        register's context_hash identifies the exact revision/criteria/dependency
        receipts the harness agreed to inspect. Terminal observations require a
        pinned report and an explicit 'all workers settled' declaration. Neither
        a timeout nor a missing callback clears the active-attempt lock.
        """
        key(observation_id, 'observation id')
        integer(expected_version, 'expected observation version', 0, 2**31-2)
        if not isinstance(status, str) or status not in {'running','paused','unknown','candidate','failed'}:
            raise StateGraphError('external status must be running, paused, unknown, candidate or failed; never VERIFIED')
        if type(quiescent) is not bool:
            raise StateGraphError('quiescent must be an explicit boolean')
        for value, label in [(context_hash, 'context hash'), (report_sha256, 'report SHA-256')]:
            if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
                raise StateGraphError(label + ' must be 64 lowercase hexadecimal characters')
        report_ref = text(report_ref, 'report reference', 2000)
        if not isinstance(detail, str) or len(detail)>8000:
            raise StateGraphError('detail must be bounded text')
        if fence is not None and type(fence) is not int:
            raise StateGraphError('fence must be an integer')
        terminal = status in {'candidate','failed'}
        if terminal and not quiescent:
            raise StateConflict('terminal result needs the external harness to attest all relevant workers/operations are quiescent')
        custody_candidate = False
        if status == 'candidate' and artifact_kind == 'git-sha1':
            from core import state_git_custody
            custody_candidate = state_git_custody.enabled()
        with self.store.transaction() as conn:
            owner = self.attempts._attempt(conn, attempt_id)
            if owner['execution_kind'] != 'external':
                raise StateConflict('external reports cannot complete or override a SkillFlow attempt')
            late_candidate = self._authorize_report(conn, owner, fence)
            if context_hash != digest(json.loads(owner['context_json'])):
                raise StateConflict('report describes a different frozen goal/contract/dependency context')
            prior_observation = conn.execute(
                'SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?',
                (attempt_id, observation_id)).fetchone()
            if prior_observation:
                # A retry binds the accepted retained report identity, not the
                # producer pathname which cleanup may already have removed.
                retry = {'attempt_id':attempt_id, 'observation_id':observation_id,
                    'expected_version':expected_version, 'context_hash':context_hash,
                    'status':status, 'report_ref':prior_observation['report_ref'],
                    'report_sha256':report_sha256, 'quiescent':quiescent,
                    'artifact':artifact, 'artifact_kind':artifact_kind,
                    'detail':detail, 'actor':self.actor}
                if digest(retry) != prior_observation['payload_hash']:
                    raise StateConflict('observation ID was already used with a different payload; append a new correction')
                return {**_public(owner), 'observation':dict(prior_observation), 'idempotent':True}
            if not prior_observation and owner['observation_version'] != expected_version:
                raise StateConflict('external observation version changed; reload before appending')
            if owner['status'] in {'failed','superseded'}:
                raise StateConflict('this external attempt is terminal; use a new attempt')
            if owner['status'] == 'candidate' and status != 'failed':
                raise StateConflict('candidate completion is immutable; record evidence or start a new attempt')
            if status == 'candidate':
                used = conn.execute(
                    'SELECT attempt_id,observation_id FROM state_external_observations '
                    'WHERE report_sha256=? LIMIT 1', (report_sha256,)).fetchone()
                if used and (used['attempt_id'] != attempt_id
                             or used['observation_id'] != observation_id):
                    raise StateConflict(
                        'candidate report digest was already bound to an earlier observation; '
                        'produce a fresh report for this candidate')
            if custody_candidate:
                # Release/authorization preconditions are checked before the
                # producer report is opened, so a released commit keeps its
                # uniform commit_released refusal even when the report path is
                # missing, malformed or non-regular.
                from core.state_git_custody_writer import check_release_precondition
                check_release_precondition(
                    conn, project_id=owner['project_id'], commit_sha=artifact)
        report_bytes = None
        prepared_descriptor = None
        if custody_candidate:
            # Platform custody preflight: read/hash-validate report bytes ONCE,
            # parse and authorize the descriptor and run base/released/
            # immutability checks BEFORE any intake runs. The authenticated
            # bytes are retained only after the final transaction commits, so
            # a refused/failed candidate leaves the report store untouched and
            # the producer path is never reopened.
            size = {'git-sha1': 40, 'sha256': 64}.get(artifact_kind) if isinstance(artifact_kind,str) else None
            if size is None or not isinstance(artifact,str) or not re.fullmatch('[0-9a-f]{'+str(size)+'}', artifact):
                raise StateGraphError('candidate requires an exact artifact digest and explicit git-sha1 or sha256 kind')
            report_bytes = _read_terminal_report_bytes(report_ref, report_sha256)
            validate_external_semantics(report_bytes, status, artifact)
            from core.state_git_custody_writer import (
                prepare_descriptor, report_git_bundle)
            descriptor = report_git_bundle(report_bytes)
            prepared_descriptor = prepare_descriptor(
                self.store, project_id=owner['project_id'],
                commit_sha=artifact, descriptor=descriptor)
            report_ref = state_report_integrity.retained_report_ref(report_sha256)
        elif terminal:
            report_ref, report_bytes = self._terminal_report(report_ref, report_sha256)
            validate_external_semantics(report_bytes, status, artifact)
        elif quiescent and late_candidate:
            # A quiescence attestation on an ABANDONED attempt settles its owner
            # row and therefore clears a deployment blocker: it must be
            # digest-verified retained evidence, never a bare path and hash.
            report_ref, report_bytes = retain_report(report_ref, report_sha256, completed=False)
        git_artifact = None
        bundle_plan = None
        if status == 'candidate':
            size = {'git-sha1': 40, 'sha256': 64}.get(artifact_kind) if isinstance(artifact_kind,str) else None
            if size is None or not isinstance(artifact,str) or not re.fullmatch('[0-9a-f]{'+str(size)+'}', artifact):
                raise StateGraphError('candidate requires an exact artifact digest and explicit git-sha1 or sha256 kind')
            if artifact_kind == 'git-sha1':
                if not custody_candidate:
                    from core.state_git_artifacts import plan_candidate, retain_candidate
                    git_artifact = retain_candidate(report_bytes, artifact)
                    # Measured 8-10.5 s for a 266 MB keyframe attempt: reading the
                    # base, encoding the delta and decoding it to compare. None of
                    # that belongs inside the single global State write lock. Plan
                    # on a READ connection while the bytes are already in hand;
                    # the write transaction below only re-checks and INSERTs.
                    with self.store.transaction() as read_conn:
                        bundle_plan = plan_candidate(read_conn, git_artifact)
        elif artifact is not None or artifact_kind is not None:
            raise StateGraphError('only a candidate report may declare the immutable artifact')
        payload = {'attempt_id':attempt_id, 'observation_id':observation_id, 'expected_version':expected_version,
                   'context_hash':context_hash, 'status':status, 'report_ref':report_ref, 'report_sha256':report_sha256,
                   'quiescent':quiescent, 'artifact':artifact, 'artifact_kind':artifact_kind,
                   'detail':detail, 'actor':self.actor}
        fingerprint = digest(payload)
        if custody_candidate:
            return self._observe_custody_candidate(
                attempt_id=attempt_id, observation_id=observation_id,
                expected_version=expected_version, context_hash=context_hash,
                status=status, report_ref=report_ref, report_sha256=report_sha256,
                quiescent=quiescent, artifact=artifact, artifact_kind=artifact_kind,
                detail=detail, fence=fence, fingerprint=fingerprint,
                report_bytes=report_bytes, project_id=owner['project_id'],
                prepared_descriptor=prepared_descriptor)
        # Hold of the single State write lock, NOT the planning time above: the
        # clock starts on the line before the transaction and stops in finally,
        # after its context manager has committed (or rolled back).
        hold_start = time.monotonic() if git_artifact is not None else None
        state = {}
        store_candidate_cb = None
        if git_artifact is not None:
            def store_candidate_cb(conn):
                from core.state_git_artifacts import store_candidate
                store_candidate(conn, git_artifact, plan=bundle_plan)
                return (git_artifact['bundle_sha256'], len(git_artifact['bundle_bytes']),
                        'delta' if bundle_plan.codec == 'zstd-prefix' else 'keyframe',
                        bundle_plan.codec)
        try:
            with self.store.transaction(write=True) as conn:
                return self._write_observation_tx(
                    conn, attempt_id=attempt_id, observation_id=observation_id,
                    expected_version=expected_version, context_hash=context_hash,
                    status=status, report_ref=report_ref, report_sha256=report_sha256,
                    quiescent=quiescent, artifact=artifact, artifact_kind=artifact_kind,
                    detail=detail, fence=fence, fingerprint=fingerprint,
                    report_bytes=report_bytes, store_candidate_cb=store_candidate_cb,
                    state=state)
        finally:
            # `with` has already committed (or rolled back) here. Measure only
            # the lock hold; never log, format or read the clock inside it.
            if state.get('retained') is not None and state.get('committed'):
                retained = state['retained']
                hold_ms = (time.monotonic() - hold_start) * 1000.0
                level = logging.WARNING if hold_ms >= BUNDLE_HOLD_WARN_SEC * 1000.0 else logging.INFO
                logger.log(level, 'candidate bundle retention hold: bundle_sha256=%s digest=%s raw_size=%d '
                                  'plan=%s codec=%s hold_ms=%.3f',
                           retained[0], retained[0], retained[1], retained[2], retained[3], hold_ms)

    def inspect(self, attempt_id):
        """Read-only observation view; never calls a runtime or opens a report URL."""
        with self.store.transaction() as conn:
            a = self.attempts._attempt(conn, attempt_id)
            if a['execution_kind'] != 'external':
                raise StateConflict('not an external attempt')
            last = conn.execute('SELECT * FROM state_external_observations WHERE attempt_id=? ORDER BY version DESC LIMIT 1',
                                (attempt_id,)).fetchone()
            return {**_public(a),'stale_inputs':not self.attempts._pins_current(conn,a),
                    'last_observation':dict(last) if last else None,
                    'execution_owner':'external harness; no AItelier worker or SkillFlow run',
                    'remote_liveness':'reported, not independently probed'}
