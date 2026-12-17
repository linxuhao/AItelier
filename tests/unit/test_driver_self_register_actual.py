import importlib.util
import importlib.metadata
import io
import json
import os
import re
from pathlib import Path
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from core.drivers import DriverRegistry
from core.state_database import StateDatabase

ROOT=Path(__file__).resolve().parents[2]

def _declared_skillflow_pin():
    """The SDK version pyproject declares — the value this test is about.

    It used to be a literal (`1.5.88`), so every pin bump left a red test behind
    that said nothing about the product: the installed SDK tracked the
    declaration, the literal did not. Binding to the declaration checks what
    actually matters — that the installed SDK IS the one pyproject pins — and
    the image-vs-pin mismatch stays a failure instead of a stale constant.
    """
    declared = re.search(r'"skillflow-py==([0-9][^"]*)"',
                         (ROOT/'pyproject.toml').read_text(encoding='utf-8'))
    assert declared, "pyproject no longer pins skillflow-py"
    return declared.group(1)

def test_exact_source_and_sdk_binding():
    import core.drivers,api.authz,api.driver_routers,cli.client
    assert importlib.metadata.version('skillflow-py') == _declared_skillflow_pin()
    for module in [core.drivers,api.authz,api.driver_routers,cli.client]:
        assert Path(module.__file__).resolve().is_relative_to(ROOT)

@pytest.fixture
def world(tmp_path,monkeypatch):
    from api import authz,driver_routers
    db=StateDatabase(str(tmp_path/'onboarding.sqlite'))
    reg=DriverRegistry(db,'synthetic-onboarding-pepper-'*3)
    owner='synthetic-onboarding-owner'
    reg.seed(owner)
    monkeypatch.setattr(authz,'driver_registry',lambda:reg)
    monkeypatch.setattr(authz,'gate_enabled',lambda:True)
    monkeypatch.setattr(authz.cf_access,'email_from_request_headers',lambda *args:None)
    spec=importlib.util.spec_from_file_location('actual_onboarding',ROOT/'scripts/driver_token.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    app=FastAPI();app.include_router(driver_routers.router)
    with TestClient(app) as client:
        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self,*args): self.close()
        def transport(request,timeout):
            body = json.loads(request.data) if request.data is not None else None
            response=client.request(request.method,request.full_url,json=body,headers=dict(request.header_items()))
            if response.status_code>=400:
                raise module.urllib.error.HTTPError(request.full_url,response.status_code,'synthetic isolated response',{},io.BytesIO(response.content))
            return Reply(response.content)
        monkeypatch.setattr(module.urllib.request,'urlopen',transport)
        call=module._call
        yield module,client,reg,call,{'X-AItelier-Admin-Token':owner}

def test_current_real_self_register_idempotence_rotate_and_private_file(world,tmp_path,capsys):
    module,client,reg,call,headers=world
    first=module.self_register('new-client','New client',home=tmp_path,call=call,owner_headers=lambda:headers)
    assert first['status']=='registered'
    path=Path(first['token_file']);token=path.read_text().strip()
    assert path.stat().st_mode&0o777==0o600 and path.parent.stat().st_mode&0o777==0o700
    assert reg.lookup_token(token)['driver_id']=='new-client'
    assert reg.get('new-client')['is_admin'] is False
    assert token not in repr(first)
    again=module.self_register('new-client','New client',home=tmp_path,call=call,owner_headers=lambda:headers)
    assert again['status']=='already_registered'
    rotated=module.self_register('new-client','New client',home=tmp_path,rotate=True,call=call,owner_headers=lambda:headers)
    assert rotated['status']=='rotated' and reg.lookup_token(token) is None
    assert reg.lookup_token(path.read_text().strip())['driver_id']=='new-client'
    assert token not in json.dumps(reg.audit())
    assert not capsys.readouterr().out

@pytest.mark.parametrize('kind',['nonadmin','wrong','reserved','existing','stale'])
def test_current_real_self_register_unauthorized_inverse(world,tmp_path,kind):
    module,client,reg,call,owner=world
    before=reg.audit()
    driver='refused-client';headers=owner
    if kind=='nonadmin':
        token=reg.register('nonadmin','Nonadmin',actor='driver:owner-cli')['token']
        headers={'X-AItelier-Driver-Token':token};before=reg.audit()
    elif kind=='wrong':headers={'X-AItelier-Admin-Token':'synthetic-wrong-owner'}
    elif kind=='reserved':driver='public'
    elif kind=='existing':
        reg.register(driver,'Existing',actor='driver:owner-cli');before=reg.audit()
    else:
        module.write_token_file(driver,'synthetic-stale-own-file',home=tmp_path)
        reg.register(driver,'Existing',actor='driver:owner-cli');before=reg.audit()
    with pytest.raises(SystemExit):
        module.self_register(driver,'Refused',home=tmp_path,call=call,owner_headers=lambda:headers)
    assert reg.audit()==before


def test_absent_driver_get_is_404_auth_and_input_refusals_stay_distinct(world):
    module,client,reg,call,headers=world
    assert client.get('/api/drivers/absent',headers=headers).status_code==404
    assert client.get('/api/drivers/owner-cli',headers=headers).status_code==200
    assert client.get('/api/drivers/absent',headers={'X-AItelier-Admin-Token':'synthetic-wrong'}).status_code==403
    assert client.post('/api/drivers',headers=headers,json={'driver_id':'bad id','display_name':'Bad'}).status_code==422


def _add_project(reg, project_id='demo'):
    with reg.db.get_connection() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS state_projects (project_id TEXT PRIMARY KEY)')
        conn.execute('INSERT OR IGNORE INTO state_projects(project_id) VALUES(?)', (project_id,))
        conn.commit()


def test_member_command_adds_reports_revision_and_is_idempotent(world, capsys, monkeypatch):
    module, client, reg, call, headers = world
    _add_project(reg, 'demo')
    reg.register('codex', 'Codex', actor='driver:owner-cli')
    before = len(reg.audit('codex'))
    added = module.set_membership('codex', 'demo', reason='join P4', headers=headers, call=call)
    assert added['changed'] is True
    assert added['revision'] == 1
    assert added['membership']['status'] == 'member'
    assert added['membership']['driver_id'] == 'codex'
    assert added['membership']['project_id'] == 'demo'
    assert len(reg.audit('codex')) == before + 1
    members = reg.project_members('demo')
    assert len(members) == 1
    assert {k: members[0][k] for k in ('project_id', 'driver_id', 'status', 'revision')} == {
        'project_id': 'demo', 'driver_id': 'codex', 'status': 'member', 'revision': 1}
    again = module.set_membership('codex', 'demo', reason='again', headers=headers, call=call)
    assert again['changed'] is False
    assert again['revision'] == 1
    assert again['membership']['status'] == 'member'
    assert len(reg.audit('codex')) == before + 1
    explicit = module.set_membership('codex', 'demo', expected_revision=1, headers=headers, call=call)
    assert explicit['changed'] is False and explicit['revision'] == 1
    removed = module.set_membership('codex', 'demo', status='removed', expected_revision=1,
                                    reason='leave', headers=headers, call=call)
    assert removed['changed'] is True and removed['revision'] == 2
    assert removed['membership']['status'] == 'removed'
    back = module.set_membership('codex', 'demo', reason='rejoin', headers=headers, call=call)
    assert back['changed'] is True and back['revision'] == 3
    assert back['membership']['status'] == 'member'
    monkeypatch.setattr(module, '_owner_headers', lambda: dict(headers))
    assert module.main(['member', 'codex', 'demo', '--status', 'removed',
                        '--reason', 'cli leave']) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed['revision'] == 4
    assert printed['membership']['status'] == 'removed'
    assert headers['X-AItelier-Admin-Token'] not in json.dumps(printed)


@pytest.mark.parametrize('kind', ['nonadmin', 'wrong_owner', 'unknown_driver', 'unknown_project',
                                  'bad_status', 'bad_reason', 'stale_revision'])
def test_member_refusals_change_nothing(world, kind):
    module, client, reg, call, owner = world
    _add_project(reg, 'demo')
    reg.register('codex', 'Codex', actor='driver:owner-cli')
    headers = owner
    target, project, kwargs = 'codex', 'demo', {}
    if kind == 'nonadmin':
        token = reg.register('nonadmin', 'Nonadmin', actor='driver:owner-cli')['token']
        headers = {'X-AItelier-Driver-Token': token}
    elif kind == 'wrong_owner':
        headers = {'X-AItelier-Admin-Token': 'synthetic-wrong-owner'}
    elif kind == 'unknown_driver':
        target = 'ghost'
    elif kind == 'unknown_project':
        project = 'missing'
    elif kind == 'bad_status':
        kwargs['status'] = 'owner'
    elif kind == 'bad_reason':
        kwargs['reason'] = '   '
    else:
        kwargs['expected_revision'] = 2
    before_audit = reg.audit()
    before_members = reg.project_members('demo')
    with pytest.raises(SystemExit) as info:
        module.set_membership(target, project, headers=headers, call=call, **kwargs)
    message = getattr(info.value, 'message', None) or str(info.value)
    assert message
    if kind == 'nonadmin':
        assert '403' in message and 'admin' in message.lower()
    elif kind == 'unknown_driver':
        assert 'no driver' in message and info.value.code == 3
    elif kind == 'unknown_project':
        assert 'no State project' in message
    elif kind == 'bad_status':
        assert 'status must be member or removed' in message and info.value.code == 3
    elif kind == 'bad_reason':
        assert 'reason' in message and info.value.code == 3
    elif kind == 'stale_revision':
        assert 'membership revision is' in message and info.value.code == 3
    assert reg.audit() == before_audit
    assert reg.project_members('demo') == before_members


def test_member_cli_refusal_exit_codes(world, monkeypatch, capsys):
    module, client, reg, call, owner = world
    _add_project(reg, 'demo')
    reg.register('codex', 'Codex', actor='driver:owner-cli')
    monkeypatch.setattr(module, '_owner_headers', lambda: dict(owner))
    assert module.main(['member', 'ghost', 'demo']) == 3
    assert 'no driver' in capsys.readouterr().err
    assert module.main(['member', 'codex', 'demo', '--reason', '  ']) == 3
    assert 'reason' in capsys.readouterr().err
    monkeypatch.setattr(module, '_owner_headers', lambda: {})
    assert module.main(['member', 'codex', 'demo']) == 2
    with pytest.raises(SystemExit) as info:
        module.main(['member', 'codex', 'demo', '--status', 'owner'])
    assert info.value.code == 2
    assert reg.project_members('demo') == []
