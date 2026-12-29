"""Design/version contracts against isolated SQLite and authenticated HTTP."""
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from api.state_only import create_app
from core.state_commands import execute
from core.state_database import StateDatabase
from core.state_service import StateService
from core.state_graph import StateConflict, StateGraphError, StateNotFound
from tests.support import state_template

SCOPE = {'mode': 'all'}


@pytest.fixture
def service(tmp_path, state_db_copy):
    s = StateService(StateDatabase(state_db_copy(state_template.state, tmp_path / 'state.sqlite')), actor='authorized-author',
                     project_read_trusted=True)
    s.create_project('game', 'Game')
    s.store.add_nodes('game', [{'key': 'work', 'goal': 'Deliver behavior', 'acceptance': [
        {'id': 'behavior', 'kind': 'test', 'description': 'Actual behavior passes'}]},
        {'key': 'other', 'goal': 'Other behavior', 'acceptance': [
        {'id': 'other', 'kind': 'test', 'description': 'Other behavior passes'}]}])
    return s


def revision(s, design_id='cooldown', expected_revision=0, **changes):
    args = dict(project_id='game', design_id=design_id, expected_revision=expected_revision,
                title='Cooldown', statement='Cooldown is two seconds.', rationale='Avoid repeated activation.',
                open_questions=[], scope=SCOPE, lifecycle_status='approved')
    return s.design.create_revision(**(args | changes))


def baseline(s, name='b1', refs=None, expected=None):
    return s.design.create_baseline('game', name, refs or [{'design_id': 'cooldown', 'revision': 1}], expected)


def bind(s, name='b1', revision=1, purpose='implements', design_revision=1):
    return s.design.bind_node('game', 'work', revision, name, [{'design_id': 'cooldown',
        'revision': design_revision, 'purpose': purpose, 'coverage_scope': SCOPE}], 'Adopt exact design inputs')


def relation(kind, did, revision=1):
    return {'type': kind, 'target': {'design_id': did, 'revision': revision}, 'rationale': 'Explicit relationship'}


def test_immutable_revisions_and_stale_edit_cas(service):
    first = revision(service)
    second = revision(service, expected_revision=1, statement='Cooldown is three seconds.')
    assert second['revision'] == 2 and second['content']['parent_revision'] == 1
    assert first == service.design.get_revision('game', 'cooldown', 1)
    with pytest.raises(StateConflict, match='revision changed'):
        revision(service, expected_revision=1)
    assert first['author'] == 'authorized-author'
    for operation in ['UPDATE state_design_revisions SET payload_json=\'{}\'', 'DELETE FROM state_design_revisions']:
        with pytest.raises(sqlite3.IntegrityError, match='immutable'), service.store.transaction(write=True) as conn:
            conn.execute(operation)


def test_concurrent_edits_do_not_overwrite(service):
    revision(service)
    def edit(i):
        try:
            return revision(service, expected_revision=1, statement=str(i))['revision']
        except StateConflict:
            return 'conflict'
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(edit, [1, 2]), key=str) == [2, 'conflict']


def test_baseline_pins_history_and_rejects_invalid_or_stale_selection(service):
    revision(service); b1 = baseline(service)
    revision(service, expected_revision=1, statement='Changed')
    assert service.design.get_baseline('game', 'b1') == b1
    assert b1['manifest']['selected_revisions'][0]['revision'] == 1
    with pytest.raises(StateConflict, match='current baseline changed'):
        baseline(service, 'b2')
    with pytest.raises(StateNotFound):
        baseline(service, 'bad', [{'design_id': 'cooldown', 'revision': 99}], 'b1')
    with pytest.raises(StateGraphError, match='exactly one'):
        baseline(service, 'bad', [{'design_id': 'cooldown', 'revision': 1}, {'design_id': 'cooldown', 'revision': 2}], 'b1')
    assert service.design.catalog('game')['current_baseline_id'] == 'b1'
    for table in ['state_design_baselines']:
        with pytest.raises(sqlite3.IntegrityError, match='immutable'), service.store.transaction(write=True) as conn:
            conn.execute('DELETE FROM ' + table)


def test_unresolved_is_never_an_approved_requirement(service):
    with pytest.raises(StateGraphError, match='unresolved'):
        revision(service, open_questions=['What about co-op?'])
    revision(service, lifecycle_status='draft', open_questions=['What about co-op?'])
    baseline(service)
    with pytest.raises(StateGraphError, match='approved'):
        bind(service)
    result = bind(service, purpose='context')
    assert result['design_context']['bindings'][0]['purpose'] == 'context'
    rendered = service.design.export_markdown('game', 'b1')['markdown']
    assert 'Non-approved statement' in rendered and 'Open questions (not approved requirements)' in rendered
    assert '### Approved statement' not in rendered


def test_exact_refs_full_supersession_and_branch_conflicts(service):
    revision(service)
    with pytest.raises(StateNotFound):
        revision(service, 'invalid', relations=[relation('depends_on', 'missing')])
    with pytest.raises(StateGraphError, match='partial-scope'):
        revision(service, 'partial', relations=[relation('supersedes', 'cooldown') | {'scope': {'mode': 'coop'}}])
    with pytest.raises(StateGraphError, match='identical scope'):
        revision(service, 'partial', scope={'mode': 'coop'}, relations=[relation('supersedes', 'cooldown')])
    revision(service, 'replacement', relations=[relation('supersedes', 'cooldown')])
    revision(service, 'branch', relations=[relation('supersedes', 'cooldown')])
    for ids in [('cooldown', 'replacement'), ('replacement', 'branch')]:
        with pytest.raises(StateConflict, match='supersession'):
            baseline(service, refs=[{'design_id': d, 'revision': 1} for d in ids])
    revision(service, 'successor', relations=[relation('supersedes', 'replacement')])
    with pytest.raises(StateConflict, match='supersession'):
        baseline(service, refs=[{'design_id': d, 'revision': 1} for d in ('cooldown', 'successor')])
    baseline(service, refs=[{'design_id': 'successor', 'revision': 1}])


def test_dependency_refs_are_exact_and_freeze_only_needed_prose(service):
    revision(service, 'interface')
    revision(service, relations=[relation('depends_on', 'interface')])
    revision(service, 'unrelated', statement='Large unrelated subsystem')
    with pytest.raises(StateGraphError, match='exact revision selected'):
        baseline(service)
    baseline(service, refs=[{'design_id': d, 'revision': 1} for d in ['interface', 'cooldown', 'unrelated']])
    binding = bind(service)
    ctx = binding['design_context']
    assert [d['design_id'] for d in ctx['design_dependencies']] == ['interface']
    assert 'Large unrelated subsystem' not in json.dumps(ctx)
    assert len(ctx['manifest']['selected_revisions']) == 3
    assert service.store.get_node('game', 'work')['dependencies'] == []


def test_deterministic_readonly_view_and_drift_detection(service):
    revision(service); baseline(service)
    original = service.design.export_markdown('game', 'b1')
    assert 'cooldown @ 1' in original['markdown'] and 'Baseline: b1' in original['markdown']
    revision(service, expected_revision=1, title='Moved section')
    baseline(service, 'b2', [{'design_id': 'cooldown', 'revision': 2}], 'b1')
    assert original == service.design.export_markdown('game', 'b1')
    assert service.design.check_markdown('game', 'b1', original['markdown'])['matches']
    assert not service.design.check_markdown('game', 'b1', original['markdown'] + 'edit')['matches']


def test_binding_freezes_external_context_and_prevents_cross_version_evidence(service):
    revision(service); baseline(service); bind(service)
    a = service.start_external_attempt('game', 'work', 2, 'harness', 'job', 'request')
    frozen = a['context']
    assert frozen['design_context']['bindings'][0]['design']['content']['statement'] == 'Cooldown is two seconds.'
    revision(service, expected_revision=1, statement='Cooldown is three seconds.')
    baseline(service, 'b2', [{'design_id': 'cooldown', 'revision': 2}], 'b1')
    # Selecting a baseline does not alter execution scope, status or dependencies.
    assert service.attempts.get(a['attempt_id'])['context'] == frozen
    assert service.design.node_bindings('game', 'work')['baseline_review_required']
    report=Path(service.db.db_path).parent/'result.txt'
    report_body=b'{"status":"candidate","settled":true,"usable":true}'
    report.write_bytes(report_body)
    candidate = service.report_external_attempt(a['attempt_id'], 'done', 0, a['context_hash'], 'candidate',
        str(report), hashlib.sha256(report_body).hexdigest(), True, 'a' * 64, 'sha256')
    assert candidate['status'] == 'candidate'
    bind(service, 'b2', revision=2, design_revision=2)
    assert service.attempts.get(a['attempt_id'])['context'] == frozen
    with pytest.raises(StateConflict, match='stale'):
        service.attempts.record_evidence(a['attempt_id'], 'e', 'behavior', 'pass', 'a' * 64,
            'reports/test.json', 'b' * 64, 'reviewer')
    with pytest.raises(StateConflict):
        service.attempts.verify('game', 'work', 3, a['attempt_id'], 'reviewer')
    assert service.attempts.get(a['attempt_id'])['status'] == 'candidate'
    new = service.start_external_attempt('game', 'work', 3, 'harness', 'job-2', 'request-2')
    assert new['context_hash'] != a['context_hash']
    assert new['context']['design_context']['baseline_id'] == 'b2'
    assert service.store.get_node('game', 'other')['revision'] == 1


def test_binding_cas_exact_selection_and_workflow_reservation(service):
    revision(service); baseline(service)
    with pytest.raises(StateGraphError, match='not selected'):
        bind(service, design_revision=2)
    bind(service)
    with pytest.raises(StateConflict, match='revision changed'):
        bind(service)
    a = service.attempts.reserve('game', 'work', 2, 'workflow', 'request')
    assert a['context']['design_context']['baseline_id'] == 'b1'
    assert a['context']['binding_snapshot_hash']
    with pytest.raises(sqlite3.IntegrityError, match='immutable'), service.store.transaction(write=True) as conn:
        conn.execute('DELETE FROM state_design_bindings')
    unbound = service.attempts.reserve('game', 'other', 1, 'workflow', 'request')
    assert 'design_context' not in unbound['context']


def test_bind_node_design_action_binds_through_the_write_surface(service):
    revision(service); baseline(service)
    args = dict(project_id='game', node_key='work', expected_revision=1, baseline_id='b1',
                bindings=[{'design_id': 'cooldown', 'revision': 1, 'purpose': 'implements',
                           'coverage_scope': SCOPE}],
                reason='Adopt exact design inputs')
    result = execute(service, 'bind_node_design', args, allow_write=True)
    assert result['revision'] == 2
    assert service.store.get_node('game', 'work')['revision'] == 2
    bound = service.design.node_bindings('game', 'work')
    assert result['binding_snapshot_hash'] == bound['binding_snapshot_hash']
    assert bound['baseline_review_required'] is False
    with pytest.raises(StateConflict, match='node revision changed'):
        execute(service, 'bind_node_design', args, allow_write=True)
    with pytest.raises(StateGraphError, match='mutating action is not available on the read surface'):
        execute(service, 'bind_node_design', args, allow_write=False)
    assert service.store.is_project_public('game') is False


def test_design_http_authorization_read_surface_and_actor_spoofing(tmp_path):
    app = create_app(str(tmp_path / 'http.sqlite'), 'x' * 32, with_mcp=False)
    client = TestClient(app)
    assert client.post('/api/state/query/design_catalog', json={'project_id': 'p'}).status_code == 401
    assert client.post('/api/state/commands/create_design_revision', json={}).status_code == 401
    client.headers['Authorization'] = 'Bearer ' + 'x' * 32
    assert client.post('/api/state/commands/create_project', json={'project_id': 'p', 'title': 'Project'}).status_code == 200
    body = dict(project_id='p', design_id='rule', expected_revision=0, title='Rule', statement='Do this',
                rationale='Because', open_questions=[], scope=SCOPE)
    assert client.post('/api/state/query/create_design_revision', json=body).status_code == 422
    assert client.post('/api/state/commands/create_design_revision', json=body | {'author': 'spoof'}).status_code == 422
    response = client.post('/api/state/commands/create_design_revision', json=body)
    assert response.status_code == 200 and response.json()['author'] == 'authenticated-state-token'
    with pytest.raises(StateGraphError, match='read surface'):
        execute(app.state.state_service, 'create_design_revision', body)
    assert 'create_design_revision' in client.get('/api/state/schema').json()['operations']


def test_old_receipt_remains_historical_after_explicit_rebinding(service):
    revision(service); baseline(service); bind(service)
    a = service.start_external_attempt('game', 'work', 2, 'harness', 'job', 'request')
    report=Path(service.db.db_path).parent/'result.txt'
    report_body=b'{"status":"candidate","settled":true,"usable":true}'
    report.write_bytes(report_body)
    service.report_external_attempt(a['attempt_id'], 'done', 0, a['context_hash'], 'candidate',
        str(report), hashlib.sha256(report_body).hexdigest(), True, 'a' * 64, 'sha256')
    service.attempts.record_evidence(a['attempt_id'], 'e', 'behavior', 'pass', 'a' * 64,
        'reports/test.json', 'c' * 64, 'reviewer')
    receipt = service.attempts.verify('game', 'work', 2, a['attempt_id'], 'reviewer')
    assert json.loads(receipt['provenance_json'])['design'] == {
        'baseline_id': 'b1', 'manifest_hash': a['context']['design_context']['manifest_hash'],
        'binding_snapshot_hash': a['context']['binding_snapshot_hash']}
    revision(service, expected_revision=1, statement='New rule')
    baseline(service, 'b2', [{'design_id': 'cooldown', 'revision': 2}], 'b1')
    assert service.store.get_node('game', 'work')['status'] == 'VERIFIED'
    bind(service, 'b2', revision=2, design_revision=2)
    assert service.store.get_node('game', 'work')['status'] == 'STALE'
    with service.store.transaction() as conn:
        historical = dict(conn.execute('SELECT * FROM state_acceptances WHERE receipt_id=?',
            (receipt['receipt_id'],)).fetchone())
    assert historical == receipt
    assert service.attempts.evidence(a['attempt_id'])[0]['verdict'] == 'pass'


def test_approved_dependency_cannot_silently_inherit_draft(service):
    revision(service, 'draft', lifecycle_status='draft', open_questions=['Unresolved'])
    revision(service, relations=[relation('depends_on', 'draft')])
    with pytest.raises(StateGraphError, match='non-approved requirement'):
        baseline(service, refs=[{'design_id': d, 'revision': 1} for d in ['cooldown', 'draft']])


def test_mcp_design_commands_share_auth_and_exact_read_contract(tmp_path):
    app = create_app(str(tmp_path / 'mcp.sqlite'), 'x' * 32)
    with TestClient(app) as client:
        def rpc(name, action, args, auth=True):
            headers = {'Accept': 'application/json, text/event-stream'}
            if auth:
                headers['Authorization'] = 'Bearer ' + 'x' * 32
            return client.post('/mcp/', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': {'action': action, 'arguments': args}}}, headers=headers)
        assert rpc('state_graph_read', 'design_catalog', {'project_id': 'p'}, False).status_code == 401
        response = rpc('state_graph_write', 'create_project', {'project_id': 'p', 'title': 'P'})
        assert not response.json()['result'].get('isError')
        body = dict(project_id='p', design_id='r', expected_revision=0, title='Rule', statement='Do this',
                    rationale='Because', open_questions=[], scope=SCOPE)
        result = rpc('state_graph_write', 'create_design_revision', body).json()['result']
        assert not result.get('isError'), result
        result = rpc('state_graph_read', 'get_design_revision', {'project_id': 'p', 'design_id': 'r', 'revision': 1}).json()['result']
        assert json.loads(result['content'][0]['text'])['result']['content']['statement'] == 'Do this'
        assert rpc('state_graph_read', 'create_design_revision', body).json()['result']['isError']


DESIGN_GUIDE = 'guide://synchronize-design-when-inputs-change'


def test_binding_view_reports_factual_state_and_guide_for_all_three_states(service):
    view = service.design.node_bindings('game', 'work')
    assert view['design_context'] is None and view['binding_snapshot_hash'] is None
    assert view['current_baseline_id'] is None and view['baseline_review_required'] is False
    assert view['project_design_present'] is False and view['node_bound'] is False
    assert view['binding_state'] == 'no_design' and view['design_guide'] == DESIGN_GUIDE
    for action in ('get_design_bindings', 'get_node'):
        served = execute(service, action, {'project_id': 'game', 'node_key': 'work'})
        assert (served['design'] if action == 'get_node' else served) == view

    revision(service)
    view = service.design.node_bindings('game', 'work')
    assert view['project_design_present'] is True and view['node_bound'] is False
    assert view['binding_state'] == 'unbound' and view['design_guide'] == DESIGN_GUIDE
    assert view['design_context'] is None and view['binding_snapshot_hash'] is None
    assert view['current_baseline_id'] is None and view['baseline_review_required'] is False

    baseline(service)
    bound = bind(service)
    view = service.design.node_bindings('game', 'work')
    assert view['project_design_present'] is True and view['node_bound'] is True
    assert view['binding_state'] == 'bound' and view['design_guide'] == DESIGN_GUIDE
    assert view['design_context'] == bound['design_context']
    assert view['binding_snapshot_hash'] == bound['binding_snapshot_hash']
    assert view['current_baseline_id'] == 'b1' and view['baseline_review_required'] is False
    served = execute(service, 'get_design_bindings', {'project_id': 'game', 'node_key': 'work'})
    assert served == view
    assert execute(service, 'get_node', {'project_id': 'game', 'node_key': 'work'})['design'] == view


def test_attempt_context_marks_unbound_design_only_when_structured_design_exists(service):
    service.store.add_nodes('game', [{'key': 'plain', 'goal': 'Plain behavior', 'acceptance': [
        {'id': 'plain', 'kind': 'test', 'description': 'Plain behavior passes'}]}])
    no_design = service.start_external_attempt('game', 'other', 1, 'harness', 'job-none', 'req-none')
    assert 'design_binding_state' not in no_design['context']
    assert 'design_context' not in no_design['context']
    assert 'binding_snapshot_hash' not in no_design['context']

    revision(service); baseline(service)
    unbound = service.start_external_attempt('game', 'plain', 1, 'harness', 'job-unbound', 'req-unbound')
    assert unbound['context']['design_binding_state'] == 'unbound'
    assert 'design_context' not in unbound['context']
    assert 'binding_snapshot_hash' not in unbound['context']
    assert service.attempts.get(unbound['attempt_id'])['context'] == unbound['context']

    bound = bind(service)
    frozen = service.start_external_attempt('game', 'work', 2, 'harness', 'job-bound', 'req-bound')
    assert frozen['context']['design_context'] == bound['design_context']
    assert frozen['context']['binding_snapshot_hash'] == bound['binding_snapshot_hash']
    assert 'design_binding_state' not in frozen['context']
    assert service.attempts.get(frozen['attempt_id'])['context'] == frozen['context']
