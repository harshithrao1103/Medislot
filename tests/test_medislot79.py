import ast
import datetime as dt
import html
import os
from pathlib import Path
from jinja2 import Environment
ROOT=Path(__file__).resolve().parents[1]
M=ROOT/'lambdas/milestone6/milestone6_lambda.py'

def functions(*names):
    tree=ast.parse(M.read_text())
    ns={'dt':dt,'html':html,'os':os}
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),str(M),'exec'),ns)
    return ns

def test_email_ist_and_html_escaping():
    ns=functions('ist','email_content','render_email')
    assert ns['ist']('2026-11-30T09:30:00Z')=='30 Nov 2026, 03:00 PM IST'
    subject,text,markup=ns['render_email']('AppointmentBooked',{'recipientName':'<script>','startTimeUTC':'2026-11-30T09:30:00Z'})
    assert '03:00 PM IST' in text and '&lt;script&gt;' in markup and '<script>' not in markup
    assert ns['render_email']('AppointmentBooked',{'role':'DOCTOR'})[0]!=subject
    for kind in ('WaitlistJoined','WaitlistLeft','WaitlistHoldOfferIssued','WaitlistHoldOfferExpired'):
        assert 'MediSlot' in ns['render_email'](kind,{})[0]

def test_queue_guard_preserves_priority_and_spare_capacity():
    ns=functions('public_claim_guard','serialize')
    class Queue:
        name='queue'
        def get_item(self,**kw): return {'Item':{'joinRevision':7}}
    ns.update(waitlist=Queue(),active_slot_entries=lambda _: [1,2],ApiError=ValueError)
    slot={'slotId':'s','capacity':10,'bookedCount':7,'holdOfferId':'o'}
    guard,limit=ns['public_claim_guard'](slot)
    assert limit==8 and guard['ConditionCheck']['ExpressionAttributeValues'][':rev']=={'N':'7'}
    slot['bookedCount']=8
    import pytest
    with pytest.raises(ValueError): ns['public_claim_guard'](slot)

def test_slot_template_compiles_and_offer_precedes_booking():
    source=(ROOT/'doctor_dashboard/templates/patient_doctor.html').read_text()
    Environment().parse(source)
    assert 'Claim Reserved Seat' in source and 'data-offer-expiry' in source
    assert source.index('Claim Reserved Seat') < source.index('data-book-slot aria-pressed')
    assert 'Date.parse(el.dataset.offerExpiry)' in source
