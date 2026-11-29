from test_medislot79 import functions
import datetime as dt
from types import SimpleNamespace

def test_independent_claim_transactions():
    ns=functions('multi_claim','multi_slot_update','serialize')
    calls=[]
    ns.update(slots=SimpleNamespace(name='slots'),waitlist=SimpleNamespace(name='queue'),ddb_client=SimpleNamespace(transact_write_items=lambda **kw:calls.append(kw)),now=lambda:dt.datetime(2026,11,29,tzinfo=dt.timezone.utc))
    for offer in ('a','b'):
        ns['multi_claim']({'offerId':offer,'doctorId':'1','slotKey':'s','PK':'SLOT#s','SK':offer})
    for call,offer in zip(calls,('a','b')):
        slot,entry=call['TransactItems']
        assert 'reservedCount=reservedCount-:one' in slot['Update']['UpdateExpression']
        assert entry['Update']['Key']['SK']=={'S':offer}
        assert entry['Update']['ExpressionAttributeValues'][':o']=={'S':offer}
        assert 'offerExpiresAt>:now' in entry['Update']['ConditionExpression']
    assert calls[0]['TransactItems'][1]!=calls[1]['TransactItems'][1]
