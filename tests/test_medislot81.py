import ast, json, os, time, uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

P = Path(__file__).resolve().parents[1]/'lambdas/appointment_api/appointment_api_lambda.py'
def setup(monkeypatch):
    monkeypatch.setenv('IDEMPOTENCY_TABLE','markers')
    monkeypatch.setenv('SLOTS_TABLE','slots')
    tree=ast.parse(P.read_text())
    ns=dict(os=os,time=time,uuid=uuid,json=json,_json_safe=str,log=Mock(),_metric=Mock(),_slot=lambda *a:None,_deactivate_blackout_slot_if_empty=Mock(),_idempotency=Mock(),_ddb_client=Mock(),_slots=Mock(),ClientError=type('ClientError',(Exception,),{}))
    ns['_idempotency'].get_item.return_value={}
    ns['_slots'].get_item.return_value={'Item':{'bookedCount':1}}
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ('_outbox','_release_seat_once')],type_ignores=[]),str(P),'exec'),ns)
    return ns

def payload(e,version=2):
    return dict(eventId=e,releaseVersion=version,appointmentId=32,doctorId=88,slotId='s',slotKey='k')

def test_outbox_identity(monkeypatch):
    n=setup(monkeypatch); cur=Mock()
    e=n['_outbox'](cur,'SLOT','s','SlotSeatFreed',payload('old'))
    args=cur.execute.call_args.args[1]
    assert args[0]==e==json.loads(args[4])['eventId']
    assert json.loads(args[4])['releaseVersion']==2

def test_reschedule_no_second_release(monkeypatch):
    n=setup(monkeypatch); n['_release_seat_once'](payload('RESCHEDULE_SLOT_FREED#saga'))
    n['_ddb_client'].transact_write_items.assert_not_called()

def test_distinct_events_same_appointment(monkeypatch):
    n=setup(monkeypatch)
    for e in ('first','second'): n['_release_seat_once'](payload(e))
    calls=n['_ddb_client'].transact_write_items.call_args_list
    assert [c.kwargs['TransactItems'][0]['Put']['Item']['idempotencyKey']['S'] for c in calls]==['seat-release-event#first','seat-release-event#second']

def test_retry_does_not_decrement(monkeypatch):
    n=setup(monkeypatch); n['_idempotency'].get_item.return_value={'Item':{'status':'COMPLETED'}}
    n['_release_seat_once'](payload('first'))
    n['_ddb_client'].transact_write_items.assert_not_called()

def test_legacy_marker_ambiguous(monkeypatch):
    n=setup(monkeypatch); n['_idempotency'].get_item.side_effect=[{}, {'Item':{'status':'COMPLETED'}}]
    with pytest.raises(RuntimeError,match='ambiguous'): n['_release_seat_once'](payload('old',1))
    n['_ddb_client'].transact_write_items.assert_not_called()

@pytest.mark.parametrize('confirmed',[0,1])
def test_legacy_zero(monkeypatch,confirmed):
    n=setup(monkeypatch); n['_slots'].get_item.return_value={'Item':{'bookedCount':0}}
    conn=Mock(); conn.cursor.return_value.__enter__=Mock(return_value=Mock(fetchone=Mock(return_value={'n':confirmed}))); conn.cursor.return_value.__exit__=Mock(return_value=False)
    n['db_connection']=lambda:conn
    if confirmed:
        with pytest.raises(RuntimeError,match='conflicts'): n['_release_seat_once'](payload('old',1))
        n['_ddb_client'].transact_write_items.assert_not_called()
    else:
        n['_release_seat_once'](payload('old',1))
        assert 'ConditionCheck' in n['_ddb_client'].transact_write_items.call_args.kwargs['TransactItems'][1]
