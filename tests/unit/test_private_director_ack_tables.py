"""Private acknowledgement policy, actual quorum/history and read boundaries."""
import ast,copy,importlib.util,subprocess
from pathlib import Path
import pytest
from core.state_commands import ProjectPrivate,execute
from core.state_database import StateDatabase
from core.state_service import StateService
from core.state_graph import StateGraphStore
from core.state_privacy import PRIVATE_STATE_TABLES,PUBLIC_STATE_TABLES
from core.director_messaging_protocol import DirectorMessageError
from tests.unit.test_driver_p2 import peers,send

TABLES={'state_director_delivery_acks','state_director_legacy_acks'}
# Multi-driver P3 (rebased onto this policy) classifies its own tables: handoff
# packages private, the enforcement switch public.
P3_PRIVATE={'state_handoffs'}
P3_PUBLIC={'state_project_enforcement'}
# The owner's project-archive switch (iss-174f3100129b457f) is PUBLIC: no read
# surface hands an anonymous caller its rows - the archive predicate is applied
# by the TRUSTED listing only (core/state_graph.py:list_projects,
# core/state_portfolio.py:projects), and project_overview/get_project read
# state_projects alone - so it joins the public set the way the enforcement
# switch did. Its read boundary is measured, not asserted here:
# tests/unit/test_project_archive_20261118.py::test_the_anonymous_list_is_untouched_by_archiving
# reds when the anonymous branch applies the predicate.
ARCHIVE_PUBLIC={'state_project_archive'}
# The retained Git bundle store holds the same private bytes as state_git_artifacts,
# and the release ledger names those digests (with their commit) and says when and
# by whom each candidate's bytes stopped being held, so it is private on the same
# terms. W9 of evidence/bundle-store-release-20261120/report.json.
BUNDLE_STORE_PRIVATE={'state_git_bundle_store','state_git_bundle_releases',
                      # M5: the old-store retirement ledger, private on the same terms.
                      'state_git_bundle_retirements'}
# Audited retirement of cross-project context run protection (3f817f6fe7): the
# retirement rows name the project, reference and node a protection was lifted
# from — the same private fields as the protections themselves — so the table is
# PRIVATE and has its own denied-reader canary in tests/support/state_canaries.py.
CONTEXT_PROTECTION_PRIVATE={'state_context_run_protection_retirements'}
# Steward home (steps 13-14): a proposal row carries the owner's decision context —
# the goal, the reason and the actions about to run — and a memory-request row
# carries the archive text itself, so both are PRIVATE and both have their own
# denied-reader canary in tests/support/state_canaries.py.
STEWARD_PRIVATE={'state_steward_proposals','state_steward_memory_requests'}
# Step 16: a scheduled reminder's instruction is the owner's (or the steward's)
# standing order to the steward, so the table is PRIVATE with its own canary too.
STEWARD_SCHEDULE_PRIVATE={'state_steward_schedules'}
# Step 19: the owner's bound chat accounts, the binding codes and the messages'
# channel sources are PRIVATE, each with its own canary as well.
CHANNEL_PRIVATE={'state_owner_channels','state_owner_channel_codes','state_message_sources',
                 'state_owner_channel_status','state_owner_channel_bind_attempts',
                 'state_owner_channel_login_requests',
                 # Step 25: the channel-down alert ledger.
                 'state_channel_alerts',
                 # Step 22: the questions pushed to the owner's channel and the answers relayed.
                 'state_owner_question_pushes','state_owner_question_answers'}
# Step 23: the family group's tables (core/state_groups.py) are PRIVATE, each with a canary.
GROUP_PRIVATE={'state_owner_groups','state_group_messages','state_group_members','state_family_memory',
               'state_family_note','state_steward_turn_audience','state_pending_groups',
               # design/steward-group-media.md: the purge ledger of a group's kept media.
               'state_group_media_purges'}
# Step 25 C4: the family lists (core/state_lists.py) are PRIVATE, with a canary.
LIST_PRIVATE={'state_steward_list_items'}
# Step 24.1a: the steward's own MCP connections - addresses, the owner's ticks, tool
# definitions, the served hash, restart markers and records, the call ledger - are
# PRIVATE, each with its own canary (the turn audience is step 23's, above).
CONNECTION_PRIVATE={'state_steward_connections','state_steward_connection_tools',
                    'state_steward_tools_served','state_steward_restart_due','state_steward_restart_done',
                    'state_steward_tool_calls',
                    # Step 24.1b: the confirmations of outward actions and the dashboard-message marks.
                    'state_steward_confirmations','state_steward_dashboard_messages',
                    # Step 24.4: the basic-capabilities routes the owner set.
                    'state_steward_capabilities'}
# Step 24.2b: the dashboard's conversation uploads (which user uploaded which file into which
# project, and where the hosts stored it) are PRIVATE, with their own canary.
UPLOAD_PRIVATE={'state_conversation_uploads'}
# Per-project platform Git custody (design/state_platform_git_custody.md section 2.2):
# the project-to-repo mapping, custody/intake/pin/migration rows, the append-only
# release ledger and GC/fsck accounting are PRIVATE, each with its own canary.
CUSTODY_PRIVATE={'state_git_projects','state_git_custody','state_git_custody_intake',
                 'state_git_custody_pins','state_git_custody_migration',
                 'state_git_custody_migration_marker',
                 'state_git_custody_maintenance_gate',
                 'state_git_custody_releases','state_git_gc_runs','state_git_fsck_runs'}
BASE='f367c46f2cd29d4d3306aa6ca540bf8c54ebbeb9'
# Both history rows replay a pre-policy source out of the git object store, so
# they need a checkout WITH history, not a docker daemon.
BASELINE_PRIVACY_OBJECT=BASE+':core/state_privacy.py'
LEGACY_MAILBOX_OBJECT='100a1886f435c3da76aab2bcf2f28c46649bb037:core/director_messaging.py'

def _git_object_present(revision_path):
    """True when this checkout can read `<revision>:<path>` out of its object store.

    A linked worktree mounted without the shared repository has no objects, so the
    row's `git show` would fail; skip and name the object instead.
    """
    root=Path(__file__).resolve().parents[2]
    try:
        return subprocess.run(['git','-C',str(root),'cat-file','-e',revision_path],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
    except OSError:
        return False

def old_sets():
    root=Path(__file__).resolve().parents[2]
    tree=ast.parse(subprocess.check_output(['git','-C',str(root),'show',BASE+':core/state_privacy.py']))
    return {n.targets[0].id:set(ast.literal_eval(n.value.args[0])) for n in tree.body
            if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name)
            and n.targets[0].id in {'PRIVATE_STATE_TABLES','PUBLIC_STATE_TABLES'}}

@pytest.mark.meta
@pytest.mark.skipif(not _git_object_present(BASELINE_PRIVACY_OBJECT),
    reason=f"needs a checkout with history: the git object {BASELINE_PRIVACY_OBJECT} is "
           "absent from this checkout, so the pre-policy baseline cannot be read (a "
           "worktree mounted without the shared repository has no objects)")
def test_policy_adds_only_two_private_ack_tables_and_preserves_public_set():
    old=old_sets()
    assert set(PRIVATE_STATE_TABLES)-old['PRIVATE_STATE_TABLES']==TABLES|P3_PRIVATE|BUNDLE_STORE_PRIVATE|CONTEXT_PROTECTION_PRIVATE|STEWARD_PRIVATE|STEWARD_SCHEDULE_PRIVATE|CHANNEL_PRIVATE|GROUP_PRIVATE|LIST_PRIVATE|CONNECTION_PRIVATE|UPLOAD_PRIVATE|CUSTODY_PRIVATE
    assert not old['PRIVATE_STATE_TABLES']-set(PRIVATE_STATE_TABLES)
    assert set(PUBLIC_STATE_TABLES)-old['PUBLIC_STATE_TABLES']==P3_PUBLIC|ARCHIVE_PUBLIC
    assert not old['PUBLIC_STATE_TABLES']-set(PUBLIC_STATE_TABLES)
    assert not (TABLES|P3_PRIVATE|BUNDLE_STORE_PRIVATE|CONTEXT_PROTECTION_PRIVATE|STEWARD_PRIVATE|STEWARD_SCHEDULE_PRIVATE|CHANNEL_PRIVATE|GROUP_PRIVATE|LIST_PRIVATE|CONNECTION_PRIVATE|UPLOAD_PRIVATE|CUSTODY_PRIVATE) & set(PUBLIC_STATE_TABLES)

def stored_director_event(service,project_id,event_type,delivery_id):
    """The one stored state_events row of this type for this delivery, payload decoded."""
    matches=[e for e in service.store.events(project_id,limit=500)
             if e['event_type']==event_type and e['payload'].get('delivery_id')==delivery_id]
    assert len(matches)==1,[(e['event_type'],e['payload']) for e in matches]
    return matches[0]['payload']

def test_own_ack_and_resolve_events_carry_the_acting_driver_actor(peers):
    # The echo filter in integrations/dsh-driver/runtime.mjs (ownEchoOnly) decides
    # "own" only from the event's own `actor`, so the emitter must stamp it. Drive the
    # real ack and resolve paths (not hand-built payloads) and read what State stored.
    _,s=peers
    d=send(s['ada'],ack_quorum=2)['result']['deliveries'][0]
    s['bob'].director_messages.acknowledge_director_message('beta',d['delivery_id'],1,'bob-ack',protocol_version='v3')
    acked=stored_director_event(s['bob'],'beta','director_message_acked',d['delivery_id'])
    assert acked['actor']=='driver:bob' and acked['driver_id']=='bob'
    assert set(acked)=={'delivery_id','driver_id','actor','acks'}
    resolved_delivery=send(s['ada'],request_key='to-resolve',ack_quorum=2)['result']['deliveries'][0]
    s['bob'].director_messages.acknowledge_director_message('beta',resolved_delivery['delivery_id'],1,'bob-ack-2',protocol_version='v3')
    s['bob'].director_messages.resolve_director_message('beta',resolved_delivery['delivery_id'],2,'bob-resolve',protocol_version='v3')
    resolved=stored_director_event(s['bob'],'beta','director_message_resolved',resolved_delivery['delivery_id'])
    assert resolved['actor']=='driver:bob' and resolved['driver_id']=='bob'
    assert set(resolved)=={'delivery_id','driver_id','actor','acks'}

def ack_ledger(db):
    with db.get_connection() as c:
        return {t:[tuple(r) for r in c.execute('SELECT * FROM '+t+' ORDER BY rowid')]
                for t in TABLES|{'state_director_deliveries','state_director_idempotency','state_events'}}

def deny_rows(service,table):
    for handle in [service.db,service.store.db]:
        with pytest.raises(ProjectPrivate):
            with handle.get_connection() as c:c.execute('SELECT * FROM '+table).fetchall()

def test_actual_quorum_history_trusted_positive_untrusted_and_foreign_acker_negative(peers):
    _,s=peers
    d=send(s['ada'],ack_quorum=2)['result']['deliveries'][0]
    before=ack_ledger(s['bob'].db)
    with pytest.raises(DirectorMessageError):
        s['ada'].director_messages.acknowledge_director_message('beta',d['delivery_id'],1,'foreign',protocol_version='v3')
    assert ack_ledger(s['bob'].db)==before
    first=s['bob'].director_messages.acknowledge_director_message('beta',d['delivery_id'],1,'bob',protocol_version='v3')['result']
    assert first['acked_count']==1 and not first['quorum_met']
    replay=s['bob'].director_messages.acknowledge_director_message('beta',d['delivery_id'],1,'again',protocol_version='v3')['result']
    assert replay['replayed'] and replay['acked_count']==1
    second=s['carol'].director_messages.acknowledge_director_message('beta',d['delivery_id'],2,'carol',protocol_version='v3')['result']
    assert second['acked_count']==2 and second['quorum_met'] and second['delivery']['status']=='resolved'
    with s['bob'].db.get_connection() as c:
        rows=c.execute('SELECT * FROM state_director_delivery_acks WHERE delivery_id=? ORDER BY driver_id',(d['delivery_id'],)).fetchall()
        assert [r['driver_id'] for r in rows]==['bob','carol'] and all(r['acked_at'] and r['ack_event_seq'] for r in rows)
    owner=StateService(s['bob'].db,actor='owner:synthetic@example.test',is_admin=True,project_read_trusted=True)
    item=owner.director_messages.list_director_messages('beta',protocol_version='v3')['result']['items'][0]
    assert item['acked_count']==2
    s['bob'].open_project('beta')
    before=ack_ledger(s['bob'].db)
    anonymous=StateService(s['bob'].db,actor='anonymous',project_read_trusted=False)
    for table in TABLES:deny_rows(anonymous,table)
    with pytest.raises(ProjectPrivate):
        execute(anonymous,'list_director_messages',{'project_id':'beta','protocol_version':'v3'})
    assert ack_ledger(s['bob'].db)==before

@pytest.mark.skipif(not _git_object_present(LEGACY_MAILBOX_OBJECT),
    reason=f"needs a checkout with history: the git object {LEGACY_MAILBOX_OBJECT} is "
           "absent from this checkout, so the pre-ack mailbox cannot be read (a "
           "worktree mounted without the shared repository has no objects)")
def test_actual_legacy_migration_retains_acknowledged_history_and_stays_private(tmp_path):
    root=Path(__file__).resolve().parents[2]
    original=tmp_path/'old_director_mailbox.py'
    original.write_bytes(subprocess.check_output(['git','-C',str(root),'show','100a1886f435c3da76aab2bcf2f28c46649bb037:core/director_messaging.py']))
    spec=importlib.util.spec_from_file_location('original_private_mailbox',original)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    db=StateDatabase(str(tmp_path/'legacy.sqlite'));store=StateGraphStore(db,project_read_trusted=True)
    store.create_project('oldsender','oldsender');store.create_project('oldtarget','oldtarget')
    old=module.SQLiteDirectorMessaging(store,'legacy-fixture',project_read_trusted=True)
    d=old.send_director_message('oldsender','fixture','old','old','retained',target_project_id='oldtarget')['result']['deliveries'][0]
    old.acknowledge_director_message('oldtarget',d['delivery_id'],1,'old-ack')
    with db.get_connection() as c:
        before=[tuple(r) for r in c.execute('SELECT * FROM state_director_deliveries')]
    from core.director_messaging import initialize
    initialize(db);initialize(db)
    with db.get_connection() as c:
        assert [tuple(r) for r in c.execute('SELECT * FROM state_director_deliveries')]==before
        assert c.execute('SELECT delivery_id FROM state_director_legacy_acks').fetchone()[0]==d['delivery_id']
        assert not c.execute('SELECT * FROM state_director_delivery_acks').fetchall()
    owner=StateService(db,actor='owner:synthetic@example.test',project_read_trusted=True,is_admin=True)
    item=owner.director_messages.list_director_messages('oldtarget',protocol_version='v3')['result']['items'][0]
    assert item['legacy_ack'] and item['quorum_met'] and item['acked_count']==0
    owner.open_project('oldtarget');before=ack_ledger(db)
    anonymous=StateService(db,actor='anonymous',project_read_trusted=False)
    for table in TABLES:deny_rows(anonymous,table)
    assert ack_ledger(db)==before
