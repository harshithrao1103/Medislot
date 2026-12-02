import ast
import datetime as dt
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo
import pytest

ROOT=Path(__file__).resolve().parents[1]
SOURCE=ROOT/'lambdas/milestone6/milestone6_lambda.py'

def load(*names, **ns):
    tree=ast.parse(SOURCE.read_text())
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),str(SOURCE),'exec'),ns)
    return ns

def test_ist_blackout_date():
    n=load('blackout_day',dt=dt,ZoneInfo=ZoneInfo)
    assert n['blackout_day']({'startTimeUTC':'2026-12-09T19:00:00Z'})==dt.date(2026,12,10)

@pytest.mark.parametrize('status,multi,expected', [('WAITING',False,4),('OFFERED',True,5),('OFFERED',False,5)])
def test_atomic_cancellation(status,multi,expected):
    client=Mock(); notice=Mock(return_value={'Put':{}}); release=Mock(return_value={'Update':{}})
    n=load('cancel_blackout_entry',now=lambda:dt.datetime.now(dt.timezone.utc),serialize=lambda v:v,waitlist=Mock(name='waitlist'),slots=Mock(name='slots'),ddb_client=client,waitlist_notice=notice,multi_slot_update=release)
    e=dict(PK='SLOT#s',SK='ENTRY#e',entryId='e',patientId='1',doctorId='2',slotId='s',slotKey='k',status=status,multiOffer=multi,offerId='o')
    n['cancel_blackout_entry'](e)
    tx=client.transact_write_items.call_args.kwargs['TransactItems']
    assert len(tx)==expected
    assert tx[0]['Update']['ExpressionAttributeValues'][':cancel']=='CANCELLED_BY_DOCTOR'
    assert 'claimInProgress' in tx[0]['Update']['ConditionExpression']
    assert 'activeWaitlistCount' in tx[1]['Update']['UpdateExpression']
    assert tx[2]['Delete']['ConditionExpression']=='entryId=:entry'
    notice.assert_called_once_with(e,'WaitlistCancelledByBlackout')
    if multi: release.assert_called_once_with(e,'release')

def test_blackout_email_revocation():
    n=load('email_content',ist=lambda x:'IST')
    assert 'revoked' in n['email_content']('WaitlistCancelledByBlackout',{'offerRevoked':True})[1]
    assert 'revoked' not in n['email_content']('WaitlistCancelledByBlackout',{})[1]

def test_open_guard():
    class ApiError(Exception): pass
    n=load('require_open',is_blackout=lambda slot,conn:True,ApiError=ApiError)
    with pytest.raises(ApiError): n['require_open']({})

def test_event_and_ui_wiring():
    assert 'WaitlistCancelledByBlackout' in (ROOT/'Cloudformation/Application_Stack.yaml').read_text()
    assert 'WAITLIST_CLEANUP_FUNCTION' in (ROOT/'Cloudformation/Application_Stack.yaml').read_text()
    assert 'CANCELLED_BY_DOCTOR' in (ROOT/'doctor_dashboard/templates/patient_waitlists.html').read_text()
