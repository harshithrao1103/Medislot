"""MediSlot Milestone 6 API and worker.

DynamoDB is the concurrency authority for waitlist registrations and holds. RDS remains
appointment system of record. Notifications use EventBridge -> Lambda -> SES with an
at-most-once dispatch claim (UNKNOWN is never resent automatically).
"""
from __future__ import annotations
import html
import datetime as dt, hashlib, json, logging, os, time, uuid
from decimal import Decimal
from zoneinfo import ZoneInfo
from contextlib import contextmanager

import boto3
from boto3.dynamodb.conditions import Key, Attr
from botocore.exceptions import ClientError
import pymysql
from milestone6_rules import fifo_waiting_entries, offer_is_expired, dispatch_id, reschedule_allowed

# Initialize logging and AWS service clients.
log = logging.getLogger(__name__); log.setLevel(logging.INFO)
ddb = boto3.resource('dynamodb')
waitlist = ddb.Table(os.environ['WAITLIST_TABLE'])
reschedule_saga = ddb.Table(os.environ['RESCHEDULE_SAGA_TABLE'])
slots = ddb.Table(os.environ['SLOTS_TABLE'])
ddb_client = boto3.client('dynamodb')
idempotency = ddb.Table(os.environ.get('IDEMPOTENCY_TABLE','medislot-dev-idempotency'))
dispatches = ddb.Table(os.environ['NOTIFICATION_TABLE'])
ssm = boto3.client('ssm'); events = boto3.client('events'); sf = boto3.client('stepfunctions'); ses = boto3.client('sesv2')

class ApiError(Exception):
    # Store the HTTP status and error message.
    def __init__(self, status, message): self.status, self.message = status, message

# Build a JSON API Gateway response with a correlation ID.
def response(status, body, cid):
    return {'statusCode': status, 'headers': {'Content-Type':'application/json','X-Correlation-ID':cid}, 'body':json.dumps(body, default=str)}
# Parse the request body and reject invalid JSON.
def body(event):
    try: return json.loads(event.get('body') or '{}')
    except Exception: raise ApiError(400,'Invalid JSON body')
# Validate the patient role and return the authenticated user ID.
def identity(event):
    c=(event.get('requestContext') or {}).get('authorizer') or {}
    if str(c.get('role','')).upper()!='PATIENT' or not str(c.get('userId','')).isdigit(): raise ApiError(403,'Patient role required')
    return str(c['userId'])
# Read a configuration parameter from SSM, with an optional default.
def param(name, default=None):
    path=os.environ.get('SSM_PREFIX','/medislot/dev/milestone6')+'/'+name
    try: return ssm.get_parameter(Name=path)['Parameter']['Value']
    except ssm.exceptions.ParameterNotFound:
        if default is not None: return str(default)
        raise

# Open an RDS connection using credentials from Secrets Manager.
def db():
    sec=json.loads(boto3.client('secretsmanager').get_secret_value(SecretId=os.environ['DB_SECRET_ARN'])['SecretString'])
    return pymysql.connect(host=os.environ['DB_HOST'],port=int(os.environ.get('DB_PORT','3306')),user=sec['username'],password=sec['password'],database=os.environ['DB_NAME'],connect_timeout=8,autocommit=False,cursorclass=pymysql.cursors.DictCursor)

# Emit a CloudWatch metric using embedded metric format.
def metric(name,value=1,unit='Count'):
    log.info(json.dumps({'_aws':{'Timestamp':int(time.time()*1000),'CloudWatchMetrics':[{'Namespace':'medislot','Dimensions':[['Environment']],'Metrics':[{'Name':name,'Unit':unit}]}]},name:value,'Environment':os.environ.get('ENVIRONMENT','unknown')}))

# Return the current timezone-aware UTC time.
def now(): return dt.datetime.now(dt.timezone.utc)
# Calculate a DynamoDB TTL timestamp in epoch seconds.
def ttl(seconds): return int(time.time())+seconds

@contextmanager
def doctor_gate(doctor):
    # Shared lock allows concurrent bookings; blackout changes take an exclusive lock.
    conn=db()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT user_id FROM doctors WHERE user_id=%s LOCK IN SHARE MODE',(int(doctor),))
        yield
    finally: conn.close()


def blackout_day(slot):
    return dt.datetime.fromisoformat(str(slot['startTimeUTC']).replace('Z','+00:00')).astimezone(ZoneInfo('Asia/Kolkata')).date()


def is_blackout(slot, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT 1 FROM doctor_blackouts WHERE doctor_id=%s AND blackout_date=%s LIMIT 1 LOCK IN SHARE MODE', (int(slot['doctorId']), blackout_day(slot)))
            return bool(cur.fetchone())
    finally:
        if own: conn.close()


def require_open(slot, conn=None):
    if is_blackout(slot, conn):
        raise ApiError(409, 'Doctor is unavailable on this blackout date')

def cancel_blackout_entry(e):
    """Atomically revoke an active registration, its hold and its durable notice."""

    # Extract patient ID and current timestamp
    patient = str(e['patientId'])
    stamp = now().isoformat()

    tx = [
        # 1. Cancel the waitlist entry and record the blackout reason
        {
            'Update': {
                'TableName': waitlist.name,
                'Key': {k: serialize(e[k]) for k in ('PK', 'SK')},

                'UpdateExpression': 'SET #s=:cancel, offerStatus=:revoked, updatedAt=:now, cancelledAt=:now, cancellationReason=:reason, notificationPending=:false',

                # Ensure status is unchanged and no seat claim is in progress
                'ConditionExpression': '#s=:expected AND attribute_not_exists(claimInProgress)',

                'ExpressionAttributeNames': {'#s': 'status'},
                'ExpressionAttributeValues': {
                    ':cancel': serialize('CANCELLED_BY_DOCTOR'),
                    ':revoked': serialize('CANCELLED'),
                    ':now': serialize(stamp),
                    ':reason': serialize('DOCTOR_BLACKOUT'),
                    ':false': serialize(False),
                    ':expected': serialize(e['status'])
                }
            }
        },

        # 2. Decrease the patient's active waitlist count by 1
        {
            'Update': {
                'TableName': waitlist.name,
                'Key': {
                    'PK': serialize(f'PATIENT#{patient}'),
                    'SK': serialize('META')
                },
                'UpdateExpression': 'SET activeWaitlistCount=activeWaitlistCount-:one',

                # Prevent the count from becoming negative
                'ConditionExpression': 'activeWaitlistCount>=:one',
                'ExpressionAttributeValues': {
                    ':one': serialize(1)
                }
            }
        },

        # 3. Delete the active patient-slot mapping
        {
            'Delete': {
                'TableName': waitlist.name,
                'Key': {
                    'PK': serialize(f'PATIENT#{patient}'),
                    'SK': serialize(f"SLOT#{e['slotId']}")
                },

                # Ensure the mapping belongs to this waitlist entry
                'ConditionExpression': 'entryId=:entry',
                'ExpressionAttributeValues': {
                    ':entry': serialize(e['entryId'])
                }
            }
        },

        # 4. Create a notification event for the cancellation email
        waitlist_notice(e, 'WaitlistCancelledByBlackout')
    ]

    # 5. Revoke the reserved seat if the patient has an active offer
    if e['status'] == 'OFFERED':

        # Release a multi-seat reservation
        if e.get('multiOffer'):
            tx.append(multi_slot_update(e, 'release'))

        # Release a single-seat reservation
        else:
            tx.append({
                'Update': {
                    'TableName': slots.name,
                    'Key': {
                        'doctorId': serialize(e['doctorId']),
                        'slotKey': serialize(e['slotKey'])
                    },

                    # Remove reservation hold details
                    'UpdateExpression': 'REMOVE holdOfferId,holdPatientId,holdExpiresAt',

                    # Ensure the correct offer is released and no claim is in progress
                    'ConditionExpression': 'holdOfferId=:o AND attribute_not_exists(holdClaiming)',

                    'ExpressionAttributeValues': {
                        ':o': serialize(e['offerId'])
                    }
                }
            })

    # Execute all operations atomically: either all succeed or all fail
    ddb_client.transact_write_items(TransactItems=tx)


def cancel_blackout_slot(slot):
    for e in active_slot_entries(slot['slotId']):
        if e.get('claimInProgress') or slot.get('holdClaiming')==e.get('offerId') and e.get('offerId'):
            # A committed claim remains a confirmed appointment; unfinished claims retry.
            conn=db()
            try:
                with conn.cursor() as cur:
                    cur.execute('SELECT appointment_id FROM appointments WHERE idempotency_key=%s AND patient_id=%s',(f"WAITLIST#{e['offerId']}",int(e['patientId'])))
                    if cur.fetchone(): _finalize_accepted_entry(e,str(e['patientId']),e['offerId'])
                    else: raise RuntimeError('Waitlist claim still in progress')
            finally: conn.close()
        else: cancel_blackout_entry(e)
    # Preserve booked inventory; deactivate only when the last booking is gone.
    try:
        slots.update_item(Key={'doctorId':str(slot['doctorId']),'slotKey':slot['slotKey']},UpdateExpression='SET #s=:inactive ADD #v :one',ConditionExpression='bookedCount=:zero AND #s=:available',ExpressionAttributeNames={'#s':'status','#v':'version'},ExpressionAttributeValues={':inactive':'INACTIVE',':available':'AVAILABLE',':zero':0,':one':1})
    except ClientError as exc:
        if exc.response['Error']['Code']!='ConditionalCheckFailedException': raise


def cleanup_blackout(detail):
    with doctor_gate(detail['doctorId']):
        return _cleanup_blackout(detail)

def _cleanup_blackout(detail):
    doctor=str(detail['doctorId']); day=dt.date.fromisoformat(detail['date'])
    start=dt.datetime.combine(day,dt.time.min,tzinfo=ZoneInfo('Asia/Kolkata')).astimezone(dt.timezone.utc)
    end=start+dt.timedelta(days=1)
    q={'KeyConditionExpression':Key('doctorId').eq(doctor)&Key('slotKey').between(start.isoformat(),end.isoformat()),'ConsistentRead':True}
    while True:
        page=slots.query(**q)
        for sl in page.get('Items',[]):
            if blackout_day(sl)==day and is_blackout(sl): cancel_blackout_slot(sl)
        if not page.get('LastEvaluatedKey'): break
        q['ExclusiveStartKey']=page['LastEvaluatedKey']
    return {'cleaned':True}


# Maximum active waitlist entries allowed per slot.
MAX_SLOT_WAITLIST = 5


# Fetch all WAITING and OFFERED entries for a slot.
def active_slot_entries(slot_id):
    kwargs = {'KeyConditionExpression': Key('PK').eq(f'SLOT#{slot_id}') & Key('SK').begins_with('ENTRY#'), 'ConsistentRead': True}
    entries = []
    while True:
        # Read each page until DynamoDB returns no continuation key.
        page = waitlist.query(**kwargs)
        entries.extend(e for e in page.get('Items', []) if e.get('status') in ('WAITING', 'OFFERED'))
        if not page.get('LastEvaluatedKey'):
            return entries
        kwargs['ExclusiveStartKey'] = page['LastEvaluatedKey']


# Check duplicate registrations and slot limits using a revision guard.
def slot_waitlist_guard(slot_id, patient):
    # Read revision BEFORE counting. Every join changes it atomically, so a
    # competing join invalidates this snapshot. Leaves only reduce occupancy.
    key = {'PK': f'SLOT#{slot_id}', 'SK': 'META'}
    meta = waitlist.get_item(Key=key, ConsistentRead=True).get('Item', {})
    revision = int(meta.get('joinRevision', 0))
    entries = active_slot_entries(slot_id)
    if any(str(e['patientId']) == patient for e in entries):
        raise ApiError(409, 'You have already joined this waitlist')
    if len(entries) >= MAX_SLOT_WAITLIST:
        raise ApiError(409, 'This slot’s waitlist is full (5/5). Please select another slot.')
    return {'Update': {'TableName': waitlist.name, 'Key': {k: serialize(v) for k,v in key.items()},
        'UpdateExpression': 'SET joinRevision = :next',
        'ConditionExpression': 'attribute_not_exists(joinRevision) OR joinRevision = :old' if revision == 0 else 'joinRevision = :old',
        'ExpressionAttributeValues': {':old': {'N': str(revision)}, ':next': {'N': str(revision+1)}}}}


# Calculate public seat capacity while protecting waitlisted patients.
def public_claim_guard(slot):
    key={'PK':f"SLOT#{slot['slotId']}",'SK':'META'}
    meta=waitlist.get_item(Key=key,ConsistentRead=True).get('Item',{})
    # Capture the revision to detect concurrent waitlist joins.
    revision=int(meta.get('joinRevision',0))
    active=active_slot_entries(slot['slotId'])
    reserved=max(len(active),(int(slot.get('reservedCount',0))+int(bool(slot.get('holdOfferId')))))
    limit=int(slot['capacity'])-reserved
    if int(slot.get('bookedCount',0))>=limit: raise ApiError(409,'Seats are reserved for the waitlist')
    return {'ConditionCheck':{'TableName':waitlist.name,'Key':{k:serialize(v) for k,v in key.items()},'ConditionExpression':'attribute_not_exists(joinRevision) OR joinRevision=:rev' if revision==0 else 'joinRevision=:rev','ExpressionAttributeValues':{':rev':{'N':str(revision)}}}},limit

# Read the patient's active waitlist counter.
def patient_waitlist_count(patient):
    meta = waitlist.get_item(Key={'PK': f'PATIENT#{patient}', 'SK': 'META'}, ConsistentRead=True).get('Item', {})
    return int(meta.get('activeWaitlistCount', 0))


# Ensure the slot is upcoming, open and has no public seat available.
def validate_join_slot(slot):
    if slot.get('status') != 'AVAILABLE' or int(slot.get('capacity', 0)) <= 0 or dt.datetime.fromisoformat(slot['startTimeUTC'].replace('Z','+00:00')) <= now():
        raise ApiError(409, 'This slot is no longer open for waitlist registration.')
    if int(slot.get('bookedCount', 0)) + max(len(active_slot_entries(slot['slotId'])),(int(slot.get('reservedCount',0))+int(bool(slot.get('holdOfferId'))))) < int(slot['capacity']):
        raise ApiError(409, 'An appointment is now available. Please book directly.')


# Reject registration when the patient reaches the waitlist limit.
def validate_patient_limit(patient, limit):
    if patient_waitlist_count(patient) >= limit:
        raise ApiError(409, f'You have reached the maximum limit of {limit} active waitlists. Please leave an existing waitlist before joining another.')


# Return active waitlisted patient names and positions to the owning doctor.
def doctor_slot_waitlist(event, cid):
    auth = (event.get('requestContext') or {}).get('authorizer') or {}
    doctor = str(auth.get('userId', ''))
    if str(auth.get('role', '')).upper() != 'DOCTOR' or not doctor.isdigit():
        raise ApiError(403, 'Doctor role required')
    slot_id = (event.get('pathParameters') or {}).get('slotId')
    find_slot(slot_id, doctor)
    entries = sorted(active_slot_entries(slot_id), key=lambda e: e['SK'])
    entries = [e for e in entries if str(e.get('doctorId')) == doctor]
    patients = []
    if entries:
        # Fetch patient names from RDS only when active entries exist.
        conn = db()
        try:
            with conn.cursor() as cur:
                for position, entry in enumerate(entries, 1):
                    cur.execute('SELECT name FROM users WHERE user_id=%s', (int(entry['patientId']),))
                    row = cur.fetchone() or {}
                    patients.append({'name': row.get('name') or 'Patient name unavailable', 'position': position, 'status': entry['status']})
        finally: conn.close()
    return response(200, {'count': len(patients), 'limit': MAX_SLOT_WAITLIST, 'patients': patients}, cid)


# Build a transaction item for a durable waitlist notification.
def waitlist_notice(item, kind):
    event_id=f"{kind}#{item['entryId']}"
    detail={k:item[k] for k in ('patientId','doctorId','slotId','entryId')}
    detail['eventId']=event_id
    if item.get('position') and kind!='WaitlistCancelledByBlackout': detail['position']=item['position']
    if kind=='WaitlistCancelledByBlackout': detail['offerRevoked']=item['status']=='OFFERED'
    return {'Put':{'TableName':waitlist.name,'Item':{k:serialize(v) for k,v in {'PK':f"NOTICE#{event_id}",'SK':'EVENT','entityType':'WAITLIST_NOTICE','kind':kind,'payload':json.dumps(detail, default=str),'ttlExpiresAt':ttl(86400*90)}.items()}}}

# Validate and atomically register a patient on a slot waitlist.
def join_waitlist(event, cid):
    identity(event)
    slot_id=(event.get('pathParameters') or {}).get('slotId')
    if not slot_id: raise ApiError(400,'slotId is required')
    with doctor_gate(find_slot(slot_id)['doctorId']):
        return _join_waitlist(event,cid)

def _join_waitlist(event, cid):
    patient=identity(event); slot_id=(event.get('pathParameters') or {}).get('slotId')
    if not slot_id: raise ApiError(400,'slotId is required')
    # Resolve the existing doctorId + slotKey inventory record; a waitlist is only valid for a full slot.
    slot=find_slot(slot_id)
    require_open(slot)
    validate_join_slot(slot)
    # Prevent patients with an existing confirmed booking from joining.
    conn=db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM appointments WHERE patient_id=%s AND slot_id=%s AND status='CONFIRMED'", (int(patient), slot_id))
            if cur.fetchone(): raise ApiError(409, 'You already have an appointment for this slot')
    finally: conn.close()
    guard=slot_waitlist_guard(slot_id, patient)
    require_open(slot)
    validate_join_slot(slot)
    limit=int(param('max-active-waitlists','5'))
    validate_patient_limit(patient, limit)
    # Create a timestamp-based entry key to preserve FIFO order.
    timestamp=now().isoformat(timespec='microseconds'); entry=uuid.uuid4().hex
    item={'PK':f'SLOT#{slot_id}','SK':f'ENTRY#{timestamp}#{entry}','entityType':'WAITLIST_ENTRY','entryId':entry,'slotId':str(slot_id),'doctorId':str(slot['doctorId']),'slotKey':slot['slotKey'],'patientId':patient,'joinedAt':timestamp,'status':'WAITING','updatedAt':timestamp,'GSI1PK':f'PATIENT#{patient}','GSI1SK':f'JOINED#{timestamp}#{entry}','ttlExpiresAt':ttl(60*60*24*90)}
    item['position']=len(active_slot_entries(slot_id))+1
    try:
        # Write the registration, counters, guards and notice atomically.
        ddb_client.transact_write_items(TransactItems=[
          guard,
          waitlist_notice(item, "WaitlistJoined"),
          {'ConditionCheck': {'TableName': slots.name, 'Key': {'doctorId': {'S': str(slot['doctorId'])}, 'slotKey': {'S': slot['slotKey']}}, 'ConditionExpression': '#st = :available AND bookedCount = :booked AND #cap = :capacity AND #v=:version', 'ExpressionAttributeNames': {'#st':'status','#cap':'capacity','#v':'version'}, 'ExpressionAttributeValues': {':version':{'N':str(slot['version'])}, ':available': {'S':'AVAILABLE'}, ':booked':{'N':str(slot.get('bookedCount',0))}, ':capacity':{'N':str(slot['capacity'])}}}},
          {'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':f'PATIENT#{patient}'},'SK':{'S':'META'}},'UpdateExpression':'SET activeWaitlistCount=if_not_exists(activeWaitlistCount,:zero)+:one','ConditionExpression':'attribute_not_exists(activeWaitlistCount) OR activeWaitlistCount < :max','ExpressionAttributeValues':{':zero':{'N':'0'},':one':{'N':'1'},':max':{'N':str(limit)}}}},
          {'Put':{'TableName':waitlist.name,'Item':{k:serialize(v) for k,v in item.items()},'ConditionExpression':'attribute_not_exists(PK) AND attribute_not_exists(SK)'}},
          {'Put':{'TableName':waitlist.name,'Item':{'PK':{'S':f'PATIENT#{patient}'},'SK':{'S':f'SLOT#{slot_id}'},'entityType':{'S':'WAITLIST_DEDUP'},'entryId':{'S':entry}},'ConditionExpression':'attribute_not_exists(PK) AND attribute_not_exists(SK)'}}])
    except ClientError as e:
        if e.response['Error']['Code']=='TransactionCanceledException':
            # Recheck business rules after a concurrent transaction conflict.
            slot_waitlist_guard(slot_id, patient)
            validate_patient_limit(patient, limit)
            latest = slots.get_item(Key={'doctorId': str(slot['doctorId']), 'slotKey': slot['slotKey']}, ConsistentRead=True).get('Item', {})
            validate_join_slot(latest)
            raise ApiError(409, 'Waitlist availability has changed. Please refresh and try again.')
        raise
    return response(201,{'entryId':entry,'status':'WAITING','slotId':str(slot_id)},cid)

# Convert Python values into low-level DynamoDB attribute values.
def serialize(v):
    if isinstance(v,str): return {'S':v}
    if isinstance(v,bool): return {'BOOL':v}
    if isinstance(v,int): return {'N':str(v)}
    return {'S':str(v)}

# Retrieve all patient waitlist records through the secondary index.
def patient_entries(patient):
    out=[]; key=None
    while True:
        q={'IndexName':'PatientWaitlistIndex','KeyConditionExpression':Key('GSI1PK').eq(f'PATIENT#{patient}'),'ConsistentRead':False}
        if key:q['ExclusiveStartKey']=key
        r=waitlist.query(**q); out.extend(r.get('Items',[])); key=r.get('LastEvaluatedKey')
        if not key:break
    return out

# Remove an active registration, release any offer and promote the next patient.
def leave_waitlist(event,cid):
    patient=identity(event); slot_id=(event.get('pathParameters') or {}).get('slotId')
    patient_rows=[x for x in patient_entries(patient) if x.get('slotId')==str(slot_id)]
    # Only waiting or offered entries can be removed.
    matches=[x for x in patient_rows if x.get('status') in ('WAITING','OFFERED')]
    if not matches and any(x.get('status')=='LEFT' for x in patient_rows):
        return response(200,{'status':'LEFT','replayed':True},cid)
    if len(matches)!=1: raise ApiError(404,'Active waitlist entry not found')
    item=matches[0]; offered=item.get('status')=='OFFERED'
    # Prepare the status change, counter decrement and dedup removal.
    tx=[{'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':item['PK']},'SK':{'S':item['SK']}},'UpdateExpression':'SET #s=:left,updatedAt=:now,offerStatus=:cancel','ConditionExpression':'#s=:expected AND attribute_not_exists(claimInProgress)','ExpressionAttributeNames':{'#s':'status'},'ExpressionAttributeValues':{':left':{'S':'LEFT'},':now':{'S':now().isoformat()},':cancel':{'S':'CANCELLED'},':expected':{'S':item['status']}}}},
         {'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':f'PATIENT#{patient}'},'SK':{'S':'META'}},'UpdateExpression':'SET activeWaitlistCount=activeWaitlistCount - :one','ConditionExpression':'activeWaitlistCount >= :one','ExpressionAttributeValues':{':one':{'N':'1'}}}},
         {'Delete':{'TableName':waitlist.name,'Key':{'PK':{'S':f"PATIENT#{patient}"},'SK':{'S':f"SLOT#{slot_id}"}}}}]
    tx.append(waitlist_notice(item, "WaitlistLeft"))
    # Release the reserved seat if the patient already has an offer.
    if offered:
        tx.append({'Update':{'TableName':slots.name,'Key':{'doctorId':{'S':item['doctorId']},'slotKey':{'S':item['slotKey']}},'UpdateExpression':'REMOVE holdOfferId,holdPatientId,holdExpiresAt','ConditionExpression':'holdOfferId=:offer AND holdPatientId=:patient AND attribute_not_exists(holdClaiming)','ExpressionAttributeValues':{':offer':{'S':item['offerId']},':patient':{'S':patient}}}})
    if offered and item.get("multiOffer"): tx[-1]=multi_slot_update(item,"release")
    try: ddb_client.transact_write_items(TransactItems=tx)
    except ClientError: raise ApiError(409,'Waitlist entry changed concurrently; refresh and retry')
    # Try to promote the next patient after releasing the offer.
    if offered:
        try: promote({'doctorId':item['doctorId'],'slotId':item['slotId'],'slotKey':item['slotKey']},cid)
        except Exception: log.exception('Promotion deferred to sweeper')
    return response(200,{'status':'LEFT'},cid)

# Return slot-level summaries or the patient's detailed waitlist history.
def list_waitlists(event,cid):
    patient=identity(event)
    requested=(event.get('queryStringParameters') or {}).get('slot_ids')
    # Return compact summaries when specific slot IDs are requested.
    if requested is not None:
        ids=list(dict.fromkeys(requested.split(','))) if requested else []
        if len(ids)>20 or any(not x or len(x)>255 for x in ids): raise ApiError(400,'Request at most 20 valid slot IDs')
        summary={}
        for slot_id in ids:
            active=active_slot_entries(slot_id)
            own=next((e for e in active if str(e['patientId'])==patient),{})
            summary[slot_id]={'count':len(active),'limit':MAX_SLOT_WAITLIST,'joined':bool(own),'offerId':own.get('offerId') if own.get('status')=='OFFERED' else None,'expiresAt':own.get('offerExpiresAt'),'position':next((i for i,e in enumerate(sorted(active,key=lambda e:e['SK']),1) if e==own),None)}
        return response(200,{'slotWaitlists':summary,'activeCount':patient_waitlist_count(patient),'patientLimit':int(param('max-active-waitlists','5'))},cid)
    items=patient_entries(patient)
    if items:
        conn=db()
        try:
            with conn.cursor() as cur:
                # Enrich each waitlist record with doctor and slot details.
                for item in items:
                    cur.execute("SELECT u.name,d.hospital_name,d.city FROM users u JOIN doctors d ON d.user_id=u.user_id WHERE u.user_id=%s",(int(item['doctorId']),))
                    doctor=cur.fetchone() or {}
                    item['doctorName']=doctor.get('name') or f"Doctor #{item['doctorId']}"
                    item['hospitalName']=doctor.get('hospital_name') or ''
                    slot_item=slots.get_item(Key={'doctorId':item['doctorId'],'slotKey':item['slotKey']},ConsistentRead=True).get('Item')
                    if item.get('status') in ('WAITING','OFFERED'):
                        active=sorted(active_slot_entries(item['slotId']), key=lambda e:e['SK'])
                        item['position']=next((i for i,e in enumerate(active,1) if e['entryId']==item['entryId']),None)
                    if slot_item:
                        item['startTimeUTC']=slot_item.get('startTimeUTC')
                        item['endTimeUTC']=slot_item.get('endTimeUTC')
                        cur.execute('SELECT name FROM consultation_types WHERE consultation_type_id=%s', (slot_item.get('consultationTypeId'),))
                        item['consultationTypeName']=(cur.fetchone() or {}).get('name')
        finally: conn.close()
    return response(200,{'waitlists':items},cid)

# Reserve available seats for waiting patients in FIFO order.
def promote(detail,cid='system'):
    with doctor_gate(detail['doctorId']):
        return _promote(detail,cid)

def _promote(detail,cid='system'):
    key={'doctorId':str(detail['doctorId']),'slotKey':detail['slotKey']}
    issued=False
    # Retry conditional conflicts using fresh slot inventory.
    for attempt in range(20):
        sl=slots.get_item(Key=key,ConsistentRead=True).get('Item',{})
        if not sl or sl.get('status')!='AVAILABLE' or dt.datetime.fromisoformat(sl['startTimeUTC'].replace('Z','+00:00'))<=now(): return issued
        if is_blackout(sl):
            cancel_blackout_slot(sl)
            return issued
        active=sorted(active_slot_entries(detail['slotId']),key=lambda e:e['SK'])
        # Retry publication of pending, unexpired offer notifications.
        for e in active:
            if e['status']=='OFFERED' and e.get('notificationPending') and not offer_is_expired(e['offerExpiresAt'],now()):
                publish('WaitlistHoldOfferIssued',{'offerId':e['offerId'],'patientId':e['patientId'],'slotId':e['slotId'],'expiresAt':e['offerExpiresAt'],'eventId':e['notificationEventId']},cid)
                waitlist.update_item(Key={'PK':e['PK'],'SK':e['SK']},UpdateExpression='SET notificationPending=:false',ExpressionAttributeValues={':false':False})
        # Drain old single-offer records before issuing new-format offers.
        if sl.get('holdOfferId'): return issued
        # Check remaining capacity before selecting the earliest waiting entry.
        reserved=int(sl.get('reservedCount',0)); booked=int(sl.get('bookedCount',0))
        waiting=fifo_waiting_entries(active)
        if not waiting or booked+reserved>=int(sl['capacity']): return issued
        entry=waiting[0]; offer=uuid.uuid4().hex; stamp=now().isoformat()
        # Limit the offer expiry to the appointment start time.
        exp=min(now()+dt.timedelta(seconds=int(param('hold-duration-seconds','900'))),dt.datetime.fromisoformat(sl['startTimeUTC'].replace('Z','+00:00'))).isoformat()
        try:
            # Reserve one seat and mark the selected entry OFFERED atomically.
            ddb_client.transact_write_items(TransactItems=[
              {'Update':{'TableName':slots.name,'Key':{k:serialize(v) for k,v in key.items()},'UpdateExpression':'SET reservedCount=if_not_exists(reservedCount,:zero)+:one,#v=#v+:one','ConditionExpression':'#st=:available AND #v=:version AND bookedCount=:booked AND #cap=:capacity AND attribute_not_exists(holdOfferId)','ExpressionAttributeNames':{'#st':'status','#v':'version','#cap':'capacity'},'ExpressionAttributeValues':{':zero':serialize(0),':one':serialize(1),':available':serialize('AVAILABLE'),':version':serialize(int(sl['version'])),':booked':serialize(booked),':capacity':serialize(int(sl['capacity']))}}},
              {'Update':{'TableName':waitlist.name,'Key':{'PK':serialize(entry['PK']),'SK':serialize(entry['SK'])},'UpdateExpression':'SET #s=:offered,offerId=:o,offerStatus=:pending,offeredAt=:now,offerExpiresAt=:exp,updatedAt=:now,notificationPending=:true,notificationEventId=:eventId,multiOffer=:true','ConditionExpression':'#s=:waiting','ExpressionAttributeNames':{'#s':'status'},'ExpressionAttributeValues':{':offered':serialize('OFFERED'),':waiting':serialize('WAITING'),':o':serialize(offer),':pending':serialize('PENDING'),':now':serialize(stamp),':exp':serialize(exp),':true':serialize(True),':eventId':serialize(f'WaitlistHoldOfferIssued#{offer}')}}}
            ])
            issued=True; metric('WaitlistPromotions')
        except ClientError as exc:
            if exc.response['Error']['Code']=='TransactionCanceledException': continue
            raise
    return issued


# Build a conditional seat-counter update for release, claim or restore.
def multi_slot_update(e, mode):
    expressions={'release':'SET reservedCount=reservedCount-:one,#v=#v+:one','claim':'SET reservedCount=reservedCount-:one,bookedCount=bookedCount+:one,#v=#v+:one','restore':'SET reservedCount=reservedCount+:one,bookedCount=bookedCount-:one,#v=#v+:one'}
    condition='bookedCount>=:one' if mode=='restore' else 'reservedCount>=:one'
    names={'#v':'version'}; values={':one':serialize(1)}
    if mode=='claim':
        condition+=' AND bookedCount < #cap AND #st=:available'; names.update({'#cap':'capacity','#st':'status'}); values[':available']=serialize('AVAILABLE')
    return {'Update':{'TableName':slots.name,'Key':{'doctorId':serialize(e['doctorId']),'slotKey':serialize(e['slotKey'])},'UpdateExpression':expressions[mode],'ConditionExpression':condition,'ExpressionAttributeNames':names,'ExpressionAttributeValues':values}}


# Atomically claim or restore a multi-seat offer and its claim marker.
def multi_claim(e, restore=False):
    values={':o':serialize(e['offerId']),':offered':serialize('OFFERED')}
    condition='#s=:offered AND offerId=:o'
    if restore:
        expression='REMOVE claimInProgress'; condition+=' AND claimInProgress=:o'
    else:
        expression='SET claimInProgress=:o'; condition+=' AND attribute_not_exists(claimInProgress) AND offerExpiresAt>:now'; values[':now']=serialize(now().isoformat())
    ddb_client.transact_write_items(TransactItems=[multi_slot_update(e,'restore' if restore else 'claim'),{'Update':{'TableName':waitlist.name,'Key':{'PK':serialize(e['PK']),'SK':serialize(e['SK'])},'UpdateExpression':expression,'ConditionExpression':condition,'ExpressionAttributeNames':{'#s':'status'},'ExpressionAttributeValues':values}}])

# Publish a domain event to EventBridge with correlation information.
def publish(kind,detail,cid):
    bus=os.environ['EVENT_BUS_NAME']
    event_id=detail.get('eventId') or (f"{kind}#{detail.get('offerId')}" if detail.get('offerId') else None)
    payload={**detail,'correlationId':cid}
    if event_id: payload['eventId']=event_id
    result=events.put_events(Entries=[{'EventBusName':bus,'Source':'medislot.milestone6','DetailType':kind,'Detail':json.dumps(payload,default=str)}])
    if result.get('FailedEntryCount',0):
        raise RuntimeError(f"EventBridge failed to publish {kind}: {result.get('Entries')}")

# Mark an offer accepted and remove its active registration bookkeeping.
def _finalize_accepted_entry(entry,patient,offer_id):
    tx_hold={'Update':{'TableName':slots.name,'Key':{'doctorId':{'S':entry['doctorId']},'slotKey':{'S':entry['slotKey']}},'UpdateExpression':'REMOVE holdOfferId,holdPatientId,holdExpiresAt,holdClaiming','ConditionExpression':'holdOfferId=:o AND holdClaiming=:o','ExpressionAttributeValues':{':o':{'S':offer_id}}}}
    ddb_client.transact_write_items(TransactItems=[
      {'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':entry['PK']},'SK':{'S':entry['SK']}},'UpdateExpression':'SET #s=:accepted,offerStatus=:accepted,acceptedAt=if_not_exists(acceptedAt,:now),updatedAt=:now','ConditionExpression':'#s=:offered AND offerId=:offer'+(' AND claimInProgress=:offer' if entry.get('multiOffer') else ''),'ExpressionAttributeNames':{'#s':'status'},'ExpressionAttributeValues':{':accepted':{'S':'ACCEPTED'},':offered':{'S':'OFFERED'},':offer':{'S':offer_id},':now':{'S':now().isoformat()}}}},
      {'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':f"PATIENT#{patient}"},'SK':{'S':'META'}},'UpdateExpression':'SET activeWaitlistCount=activeWaitlistCount-:one','ConditionExpression':'activeWaitlistCount >= :one','ExpressionAttributeValues':{':one':{'N':'1'}}}},
      {'Delete':{'TableName':waitlist.name,'Key':{'PK':{'S':f"PATIENT#{patient}"},'SK':{'S':f"SLOT#{entry['slotId']}"}}}}]+([] if entry.get("multiOffer") else [tx_hold]))

# Claim a reserved seat, persist the appointment and recover failed attempts.
def accept_offer(event,cid):
    patient=identity(event); offer=(event.get('pathParameters') or {}).get('offerId')
    entries=[e for e in patient_entries(patient) if e.get('offerId')==offer]
    if len(entries)!=1: raise ApiError(404,'Offer not found')
    with doctor_gate(entries[0]['doctorId']):
        return _accept_offer(event,cid)


def _accept_offer(event,cid):
    patient=identity(event); offer_id=(event.get('pathParameters') or {}).get('offerId')
    entries=[x for x in patient_entries(patient) if x.get('offerId')==offer_id]
    if len(entries)!=1: raise ApiError(404,'Offer not found')
    e=entries[0]
    # Recover a prior successful RDS commit if the caller or Lambda retried after a timeout.
    conn=db(); existing=None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT appointment_id FROM appointments WHERE idempotency_key=%s AND patient_id=%s",(f'WAITLIST#{offer_id}',int(patient)))
            existing=cur.fetchone()
        if existing:
            if e.get('status')=='OFFERED':
                guard=waitlist.get_item(Key={'PK':f'PATIENT#{patient}','SK':f"SLOT#{e['slotId']}"},ConsistentRead=True).get('Item')
                if guard: _finalize_accepted_entry(e,patient,offer_id)
            if e.get('status') not in ('OFFERED','ACCEPTED'):
                raise ApiError(409,'This offer is no longer active')
            return response(200,{'appointmentId':existing['appointment_id'],'status':'CONFIRMED','replayed':True},cid)
    finally: conn.close()
    # Reject inactive or expired offers before claiming capacity.
    if e.get('status')!='OFFERED': raise ApiError(409,'This offer is no longer active')
    if offer_is_expired(e['offerExpiresAt'],now()): raise ApiError(409,'Offer expired')
    require_open(find_slot(e['slotId'],e['doctorId']))
    try:
        if e.get("multiOffer"): multi_claim(e)
        else:
            slots.update_item(Key={'doctorId':e['doctorId'],'slotKey':e['slotKey']},UpdateExpression='SET bookedCount=bookedCount+:one, #v=#v+:one,holdClaiming=:offer',ConditionExpression='#st=:available AND holdOfferId=:offer AND holdPatientId=:patient AND holdExpiresAt>:now AND bookedCount < #cap AND attribute_not_exists(holdClaiming)',ExpressionAttributeNames={'#v':'version','#st':'status','#cap':'capacity'},ExpressionAttributeValues={':one':1,':offer':offer_id,':patient':patient,':now':now().isoformat(),':available':'AVAILABLE'})
    except ClientError: raise ApiError(409,'Offer is no longer available')
    conn=None; appointment_id=None; committed=False
    try:
        # Persist the appointment and booking event in the same RDS transaction.
        conn=db()
        with conn.cursor() as cur:
            slot_item=slots.get_item(Key={'doctorId':e['doctorId'],'slotKey':e['slotKey']},ConsistentRead=True).get('Item')
            if not slot_item: raise RuntimeError('Slot metadata missing in DynamoDB')
            require_open(slot_item,conn)
            start_time=dt.datetime.fromisoformat(str(slot_item['startTimeUTC']).replace('Z','+00:00')).replace(tzinfo=None)
            cur.execute("SELECT fee FROM consultation_types WHERE consultation_type_id=%s AND doctor_id=%s",(int(slot_item['consultationTypeId']),int(e['doctorId'])))
            consult=cur.fetchone()
            if not consult: raise RuntimeError('Consultation type metadata missing')
            cur.execute("INSERT INTO appointments(patient_id,doctor_id,slot_id,start_time_utc,status,fee,idempotency_key) VALUES(%s,%s,%s,%s,'CONFIRMED',%s,%s)",(int(patient),int(e['doctorId']),e['slotId'],start_time,consult['fee'],f'WAITLIST#{offer_id}'))
            appointment_id=cur.lastrowid
            payload={'appointmentId':appointment_id,'patientId':int(patient),'doctorId':int(e['doctorId']),'slotId':e['slotId'],'correlationId':cid}
            cur.execute("INSERT INTO event_outbox(event_id,aggregate_type,aggregate_id,event_type,payload,status) VALUES(%s,'APPOINTMENT',%s,'AppointmentBooked',%s,'PENDING')",(uuid.uuid4().hex,str(appointment_id),json.dumps(payload)))
        # Commit the appointment before finalizing the DynamoDB entry.
        conn.commit(); committed=True
        metric('AppointmentsBooked')
        updated_slot=slot_item
        if int(updated_slot.get('capacity',0))>0:
            metric('SlotUtilisationPercent',round((int(updated_slot.get('bookedCount',0))/int(updated_slot['capacity']))*100,2),unit='Percent')
        _finalize_accepted_entry(e,patient,offer_id)
        return response(201,{'appointmentId':appointment_id,'status':'CONFIRMED'},cid)
    except Exception:
        try: conn.rollback()
        except Exception: pass
        # Compensate only when the appointment was not committed.
        if not committed:
            # Restore the offer hold if RDS did not commit. The same offer can be retried until expiry.
            if e.get("multiOffer"): multi_claim(e,restore=True)
            else:
                slots.update_item(Key={'doctorId':e['doctorId'],'slotKey':e['slotKey']},UpdateExpression='SET bookedCount=bookedCount-:one,#v=#v+:one,holdOfferId=:offer,holdPatientId=:patient,holdExpiresAt=:expiry REMOVE holdClaiming',ConditionExpression='bookedCount>=:one AND holdClaiming=:offer',ExpressionAttributeNames={'#v':'version'},ExpressionAttributeValues={':one':1,':offer':offer_id,':patient':patient,':expiry':e['offerExpiresAt']})
        raise
    finally:
        if conn: conn.close()

# Sweep expired offers, release seats and retry pending notifications or promotions.
def expire_offers(event,cid):
    # TTL is cleanup only. The minute sweeper performs the business transition and seat release.
    now_iso=now().isoformat()
    # Select expired offers and records requiring background recovery.
    expired_filter=Attr('status').eq('OFFERED') & Attr('offerExpiresAt').lt(now_iso)
    notification_retry_filter=Attr('status').eq('EXPIRED') & Attr('notificationPending').eq(True)
    promotion_retry_filter=Attr('status').eq('EXPIRED') & Attr('promotionPending').eq(True)
    kwargs={'FilterExpression':expired_filter | notification_retry_filter | promotion_retry_filter | Attr('entityType').eq('WAITLIST_NOTICE') | Attr('status').eq('WAITING') | Attr('status').eq('OFFERED')}
    expired=0
    while True:
        page=waitlist.scan(**kwargs)
        for e in page.get('Items',[]):
            try:
                # Publish durable join or leave notices before deleting them.
                if e.get('entityType')=='WAITLIST_NOTICE':
                    publish(e['kind'],json.loads(e['payload']),cid)
                    waitlist.delete_item(Key={'PK':e['PK'],'SK':e['SK']})
                    continue
                if e.get('status') in ('WAITING','OFFERED'):
                    sl=slots.get_item(Key={'doctorId':e['doctorId'],'slotKey':e['slotKey']},ConsistentRead=True).get('Item')
                    if sl:
                        with doctor_gate(sl["doctorId"]):
                            if is_blackout(sl):
                                cancel_blackout_slot(sl)
                                continue
                if e.get('status')=='OFFERED' and not e.get('notificationPending') and not offer_is_expired(e['offerExpiresAt'],now()): continue
                if e.get('status')=='WAITING' or (e.get('status')=='OFFERED' and not offer_is_expired(e['offerExpiresAt'],now())):
                    promote(e,cid)
                    continue
                # Retry unfinished work for already expired offers.
                if e.get('status')=='EXPIRED':
                    if e.get('notificationPending'):
                        publish('WaitlistHoldOfferExpired',{'offerId':e['offerId'],'patientId':e['patientId'],'slotId':e['slotId'],'eventId':e.get('notificationEventId') or f"WaitlistHoldOfferExpired#{e['offerId']}"},cid)
                        waitlist.update_item(Key={'PK':e['PK'],'SK':e['SK']},UpdateExpression='SET notificationPending=:false',ExpressionAttributeValues={':false':False})
                    if e.get('promotionPending'):
                        promote({'doctorId':e['doctorId'],'slotId':e['slotId'],'slotKey':e['slotKey']},cid)
                        waitlist.update_item(Key={'PK':e['PK'],'SK':e['SK']},UpdateExpression='SET promotionPending=:false',ExpressionAttributeValues={':false':False})
                    continue
                sl=slots.get_item(Key={'doctorId':e['doctorId'],'slotKey':e['slotKey']},ConsistentRead=True).get('Item',{})
                # Check RDS before releasing a seat involved in an unfinished claim.
                if sl.get('holdClaiming')==e['offerId'] or e.get('claimInProgress')==e['offerId']:
                    conn=db()
                    try:
                        with conn.cursor() as cur:
                            cur.execute('SELECT appointment_id FROM appointments WHERE idempotency_key=%s AND patient_id=%s',(f"WAITLIST#{e['offerId']}",int(e['patientId'])))
                            if cur.fetchone(): _finalize_accepted_entry(e,e['patientId'],e['offerId'])
                            else: log.warning('Unresolved waitlist claim offer=%s',e['offerId'])
                    finally: conn.close()
                    continue
                patient=e['patientId']; event_id=f"WaitlistHoldOfferExpired#{e['offerId']}"
                # Release capacity and expire the entry in one transaction.
                ddb_client.transact_write_items(TransactItems=[
                  multi_slot_update(e,"release") if e.get("multiOffer") else {'Update':{'TableName':slots.name,'Key':{'doctorId':{'S':e['doctorId']},'slotKey':{'S':e['slotKey']}},'UpdateExpression':'REMOVE holdOfferId,holdPatientId,holdExpiresAt','ConditionExpression':'holdOfferId=:o AND holdPatientId=:p AND attribute_not_exists(holdClaiming)','ExpressionAttributeValues':{':o':{'S':e['offerId']},':p':{'S':patient}}}},
                  {'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':e['PK']},'SK':{'S':e['SK']}},'UpdateExpression':'SET #s=:expired,offerStatus=:expired,updatedAt=:now,notificationPending=:true,promotionPending=:true,notificationEventId=:eventId','ConditionExpression':'#s=:offered AND offerId=:o AND attribute_not_exists(claimInProgress)','ExpressionAttributeNames':{'#s':'status'},'ExpressionAttributeValues':{':expired':{'S':'EXPIRED'},':offered':{'S':'OFFERED'},':o':{'S':e['offerId']},':now':{'S':now_iso},':true':{'BOOL':True},':eventId':{'S':event_id}}}},
                  {'Update':{'TableName':waitlist.name,'Key':{'PK':{'S':f'PATIENT#{patient}'},'SK':{'S':'META'}},'UpdateExpression':'SET activeWaitlistCount=activeWaitlistCount-:one','ConditionExpression':'activeWaitlistCount >= :one','ExpressionAttributeValues':{':one':{'N':'1'}}}},
                  {'Delete':{'TableName':waitlist.name,'Key':{'PK':{'S':f"PATIENT#{patient}"},'SK':{'S':f"SLOT#{e['slotId']}"}}}}
                ])
                # Notify the patient and attempt to promote the next waiting entry.
                publish('WaitlistHoldOfferExpired',{'offerId':e['offerId'],'patientId':patient,'slotId':e['slotId'],'eventId':event_id},cid)
                waitlist.update_item(Key={'PK':e['PK'],'SK':e['SK']},UpdateExpression='SET notificationPending=:false',ExpressionAttributeValues={':false':False})
                promote({'doctorId':e['doctorId'],'slotId':e['slotId'],'slotKey':e['slotKey']},cid)
                waitlist.update_item(Key={'PK':e['PK'],'SK':e['SK']},UpdateExpression='SET promotionPending=:false',ExpressionAttributeValues={':false':False})
                expired+=1; metric('OffersExpired')
            except Exception as exc:
                log.exception('Waitlist sweep item failed; will retry')
                continue
        if not page.get('LastEvaluatedKey'): break
        kwargs['ExclusiveStartKey']=page['LastEvaluatedKey']
    return {'expired':expired}

# Create a unique dispatch record to prevent duplicate email attempts.
def claim_dispatch(dispatch_id, event_type, recipient):
    try:

        # Create a notification dispatch record
        dispatches.put_item(
            Item={
                'dispatchId': dispatch_id,
                'status': 'PROCESSING',
                'eventType': event_type,
                'recipientId': str(recipient),
                'createdAt': now().isoformat()
            },

            # Insert only if the dispatch ID does not exist
            ConditionExpression='attribute_not_exists(dispatchId)'
        )

        return True

    except ClientError as e:

        # Return False if the record already exists
        if e.response['Error']['Code'] == 'ConditionalCheckFailedException':
            return False

        raise

# Look up a user's email address in RDS.
def email_for(cur, user_id):
    cur.execute("SELECT email FROM users WHERE user_id=%s", (user_id,))
    row=cur.fetchone(); return row.get('email') if row else None

# Choose the email subject and message for each notification type.
def email_content(kind,detail):
    start=ist(detail.get('startTimeUTC') or detail.get('start_time_utc'))
    if kind=='WaitlistCancelledByBlackout':
        return 'MediSlot waitlist cancelled — doctor unavailable', 'Your waitlist entry has been cancelled because your doctor is unavailable on the selected date.' + (' Your 15-minute reservation offer has been revoked.' if detail.get('offerRevoked') else '') + ' Please choose another appointment date.'
    if kind=='WaitlistJoined': return 'MediSlot waitlist joined', f'You have joined the waitlist for your selected appointment. We will notify you if an offer is available.'
    if kind=='WaitlistLeft': return 'MediSlot waitlist left', f'You have left the waitlist for your selected appointment.'
    if kind=='AppointmentBooked':
        return 'MediSlot appointment confirmed', f"Your appointment has been confirmed.\nStart (IST): {start}\nOpen MediSlot to view the full appointment details."
    if kind=='AppointmentRescheduled':
        return 'MediSlot appointment rescheduled', f"Your appointment has been successfully rescheduled.\nStart (IST): {start}\nOpen MediSlot to view the updated appointment."
    if kind=='AppointmentCancelledByPatient':
        return 'MediSlot appointment cancelled', f"An appointment was cancelled by the patient.\nOpen MediSlot for the appointment and refund details."
    if kind=='AppointmentCancelledByDoctor':
        return 'MediSlot appointment cancelled by doctor', f"Your doctor cancelled the appointment.\nOpen MediSlot for refund details."
    if kind=='WaitlistHoldOfferIssued':
        return 'MediSlot waitlist offer available', f"A seat is available for your waitlisted slot.\nOffer expires at: {ist(detail.get('expiresAt'))}.\nSign in to MediSlot and accept the offer before it expires."
    if kind=='WaitlistHoldOfferExpired':
        return 'MediSlot waitlist offer expired', f"Your exclusive waitlist offer for your selected appointment has expired. The seat is no longer reserved for you."
    if kind=='Reminder24H':
        return 'MediSlot appointment reminder — 24 hours', f"This is a reminder that you have an appointment in approximately 24 hours.\nStart (IST): {start}\nPlease open MediSlot to review the details."
    if kind=='Reminder2H':
        return 'MediSlot appointment reminder — 2 hours', f"This is a reminder that you have an appointment in approximately 2 hours.\nStart (IST): {start}\nPlease open MediSlot to review the details."
    return f'MediSlot notification: {kind}', json.dumps(detail,default=str) if detail.get('role')=='DOCTOR' else 'Open MediSlot to view your notification details.'

# Convert a timestamp to a readable IST date and time.
def ist(value):
    if not value: return 'See MediSlot dashboard'
    try:
        value=dt.datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if value.tzinfo is None: value=value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone(dt.timedelta(hours=5,minutes=30))).strftime('%d %b %Y, %I:%M %p IST')
    except ValueError: return 'See MediSlot dashboard'

# Build plain-text and HTML emails with recipient-specific details.
def render_email(kind,detail):
    subject,message=email_content(kind,detail)
    if detail.get('role')=='DOCTOR':
        subject={'AppointmentBooked':'MediSlot new patient appointment','AppointmentRescheduled':'MediSlot patient appointment rescheduled','AppointmentCancelledByPatient':'MediSlot patient appointment cancelled'}.get(kind,subject)
        message={'AppointmentBooked':'A patient has booked an appointment with you.', 'AppointmentRescheduled':'A patient has rescheduled an appointment with you.', 'AppointmentCancelledByPatient':'A patient has cancelled an appointment with you.'}.get(kind,message)
    # Collect available appointment and offer details for the email.
    fields=[('Appointment ID',detail.get('appointmentId')),('Patient',detail.get('patientName')),('Doctor',detail.get('doctorName')),('Specialization',detail.get('specialization')),('Consultation',detail.get('consultation')),('Start',ist(detail.get('startTimeUTC'))),('End',ist(detail.get('endTimeUTC')) if detail.get('endTimeUTC') else None),('Fee (INR)',detail.get('fee')),('Refund (INR)',detail.get('refund')),('Queue position at joining',detail.get('position')),('Previous slot',detail.get('oldSlotId') if detail.get('role')=='DOCTOR' else None),('Previous time',ist(detail.get('oldStartTimeUTC')) if detail.get('oldStartTimeUTC') else None),('Offer expires',ist(detail.get('expiresAt')) if detail.get('expiresAt') else None)]
    if kind=='WaitlistCancelledByBlackout': fields=[(k,v) for k,v in fields if k not in ('Fee (INR)','Appointment ID','Refund (INR)')]
    fields=[(k,str(v)) for k,v in fields if v is not None]
    greeting='Dear '+str(detail.get('recipientName') or 'MediSlot user')+','
    text=greeting+'\n\n'+message+'\n\n'+'\n'.join(k+': '+v for k,v in fields)+'\n\nTeam MediSlot'
    # Escape dynamic content before inserting it into HTML.
    esc=html.escape
    rows=''.join(f'<tr><td style="padding:8px;color:#475569">{esc(k)}</td><td style="padding:8px">{esc(v)}</td></tr>' for k,v in fields)
    portal=os.environ.get('PORTAL_URL','')
    link=f'<p><a href="{esc(portal,quote=True)}" style="background:#087f80;color:white;padding:12px;text-decoration:none">Open MediSlot</a></p>' if portal.startswith('https://') else ''
    if link: text+='\n'+portal
    markup=f'<html><body style="font-family:Arial;color:#172b35"><div style="max-width:600px;margin:auto;border:1px solid #ddd"><h1 style="background:#087f80;color:white;padding:24px">MediSlot</h1><div style="padding:24px"><h2>{esc(subject)}</h2><p>{esc(greeting)}</p><p>{esc(message).replace(chr(10),"<br>")}</p><table style="width:100%;background:#f1f5f9">{rows}</table><p>Open MediSlot to manage your appointment.</p>{link}<p>Team MediSlot</p></div></div></body></html>'
    return subject,text,markup

# Send an email through SES after claiming its unique dispatch record.
def send_once(dispatch_id, kind, recipient, detail):
    sender=param('ses-sender-email')
    if '@' not in sender or sender.startswith('CONFIGURE_'):
        raise RuntimeError('Configure a verified SES sender email in SSM before enabling notifications')
    subject,message,markup=render_email(kind,detail)
    # Skip the send if a dispatch record already exists.
    if not claim_dispatch(dispatch_id,kind,recipient): return False
    try:
        ses.send_email(FromEmailAddress=sender,Destination={'ToAddresses':[recipient]},Content={'Simple':{'Subject':{'Data':subject},'Body':{'Text':{'Data':message,'Charset':'UTF-8'},'Html':{'Data':markup,'Charset':'UTF-8'}}}})
        dispatches.update_item(Key={'dispatchId':dispatch_id},UpdateExpression='SET #s=:sent,sentAt=:now',ExpressionAttributeNames={'#s':'status'},ExpressionAttributeValues={':sent':'SENT',':now':now().isoformat()})
        return True
    except Exception as exc:
        # An uncertain SES result is terminal UNKNOWN: do not risk a duplicate send.
        dispatches.update_item(Key={'dispatchId':dispatch_id},UpdateExpression='SET #s=:unknown,lastError=:err',ExpressionAttributeNames={'#s':'status'},ExpressionAttributeValues={':unknown':'FAILED' if isinstance(exc,ClientError) and exc.response.get('ResponseMetadata',{}).get('HTTPStatusCode',500)<500 else 'UNKNOWN',':err':str(exc)[:500]})
        log.error('Notification dispatch failed id=%s type=%s',dispatch_id,kind)
        metric('NotificationSendFailed' if isinstance(exc,ClientError) and exc.response.get('ResponseMetadata',{}).get('HTTPStatusCode',500)<500 else 'NotificationSendUnknown')
        return False

# Enrich event details, select recipients and dispatch notification emails.
def notify(event,cid):
    detail=event.get('detail') or {}; kind=event.get('detail-type') or event.get('DetailType')
    if kind=='WaitlistHoldOfferIssued' and detail.get('expiresAt') and offer_is_expired(detail['expiresAt'],now()): return {'sent':0,'recipients':0}
    if kind=='WaitlistHoldOfferIssued' and detail.get('slotId'):
        sl=find_slot(detail['slotId'],detail.get('doctorId'))
        if is_blackout(sl) or not any(e.get('offerId')==detail.get('offerId') and e.get('status')=='OFFERED' for e in active_slot_entries(detail['slotId'])): return {'sent':0,'recipients':0}
    conn=db(); recipients=[]
    try:
        with conn.cursor() as cur:
            # Resolve appointment details and determine notification recipients.
            appointment_id=detail.get('appointmentId') or detail.get('appointment_id')
            if appointment_id:
                cur.execute("SELECT patient_id,doctor_id,slot_id,start_time_utc,fee FROM appointments WHERE appointment_id=%s",(appointment_id,)); ap=cur.fetchone()
                if ap:
                    detail.setdefault('slotId',detail.get('slot_id') or ap['slot_id'])
                    detail.setdefault('startTimeUTC',detail.get('start_time_utc') or (ap['start_time_utc'].isoformat() if ap['start_time_utc'] else None))
                    detail.setdefault('patientId',ap['patient_id']); detail.setdefault('doctorId',ap['doctor_id']); detail.setdefault('fee',ap['fee'])
                    patient_mail=email_for(cur,ap['patient_id']); doctor_mail=email_for(cur,ap['doctor_id'])
                    if kind in ('AppointmentBooked','AppointmentRescheduled'):
                        recipients=[(x,r) for x,r in ((patient_mail,'PATIENT'),(doctor_mail,'DOCTOR')) if x]
                    elif kind=='AppointmentCancelled':
                        recipients=([(patient_mail,'PATIENT')] if patient_mail else []) if detail.get('actor')=='DOCTOR' else [(x,r) for x,r in ((patient_mail,'PATIENT'),(doctor_mail,'DOCTOR')) if x]
                        kind='AppointmentCancelledByDoctor' if detail.get('actor')=='DOCTOR' else 'AppointmentCancelledByPatient'
            elif detail.get('patientId') or detail.get('patient_id'):
                mail=email_for(cur,detail.get('patientId') or detail.get('patient_id')); recipients=[(mail,"PATIENT")] if mail else []
            # Enrich the notification with slot and consultation information.
            if detail.get('slotId'):
                try:
                    sl=find_slot(detail['slotId'],detail.get('doctorId'))
                    detail.setdefault('doctorId',sl['doctorId']); detail.setdefault('startTimeUTC',sl.get('startTimeUTC')); detail['endTimeUTC']=sl.get('endTimeUTC')
                    cur.execute('SELECT name,fee FROM consultation_types WHERE consultation_type_id=%s',(sl.get('consultationTypeId'),)); ct=cur.fetchone() or {}; detail['consultation']=ct.get('name'); detail.setdefault('fee',ct.get('fee'))
                except ApiError: pass
            for role in ('patient','doctor'):
                if detail.get(role+'Id'):
                    cur.execute('SELECT name FROM users WHERE user_id=%s',(detail[role+'Id'],)); detail[role+'Name']=(cur.fetchone() or {}).get('name')
            if detail.get('doctorId'):
                cur.execute('SELECT s.specialization_name FROM doctors d JOIN specializations s ON s.specialization_id=d.specialization_id WHERE d.user_id=%s',(detail['doctorId'],)); detail['specialization']=(cur.fetchone() or {}).get('specialization_name')
            if appointment_id and kind.startswith('AppointmentCancelled'):
                cur.execute('SELECT refund_amount FROM refund_ledger WHERE appointment_id=%s',(appointment_id,)); detail['refund']=(cur.fetchone() or {}).get('refund_amount')
    finally: conn.close()
    if detail.get('reminderAppointmentId'): detail['appointmentId']=detail['reminderAppointmentId']
    sent=0
    # Generate a stable dispatch identity for each recipient.
    for recipient,role in recipients:
        identity=detail.get('eventId') or event.get('eventId') or detail.get('appointmentId') or detail.get('appointment_id') or detail.get('offerId') or detail.get('reminderKey')
        did=dispatch_id(identity,kind,recipient)
        sent += bool(send_once(did,kind,recipient,{**detail,"role":role,"recipientName":detail.get(role.lower()+"Name")}))
    metric('NotificationsDispatched',sent); return {'sent':sent,'recipients':len(recipients)}

# Find upcoming confirmed appointments and send due reminders.
def reminder_dispatch(event,cid):
    conn=db(); due=[]; current=now().replace(tzinfo=None)
    try:
        with conn.cursor() as cur:
            for label,hours in [('24H',int(param('reminder-24h-hours','24'))),('2H',int(param('reminder-2h-hours','2')))]:
                # Five-minute bucket catches appointments entering the reminder window; status is rechecked here.
                cur.execute("SELECT appointment_id,patient_id,doctor_id,slot_id,start_time_utc FROM appointments WHERE status='CONFIRMED' AND start_time_utc BETWEEN %s AND %s",(current+dt.timedelta(hours=hours)-dt.timedelta(minutes=5),current+dt.timedelta(hours=hours)))
                for ap in cur.fetchall(): due.append((label,ap))
            sent=0
            for label,ap in due:
                recipient=email_for(cur,ap['patient_id'])
                if not recipient: continue
                # Recheck status and start time to avoid sending stale reminders.
                cur.execute("SELECT status,start_time_utc FROM appointments WHERE appointment_id=%s",(ap['appointment_id'],)); latest=cur.fetchone()
                if not latest or latest['status']!='CONFIRMED' or latest['start_time_utc']!=ap['start_time_utc']: continue
                result=notify({'detail-type':f'Reminder{label}','detail':{'patientId':ap['patient_id'],'doctorId':ap['doctor_id'],'slotId':ap['slot_id'],'startTimeUTC':ap['start_time_utc'].isoformat(),'reminderAppointmentId':ap['appointment_id'],'eventId':f"{ap['appointment_id']}#{ap['start_time_utc'].isoformat()}#{label}"}},cid)
                sent += result['sent']
        metric('NotificationsDispatched',sent); return {'examined':len(due),'sent':sent}
    finally: conn.close()

# Find exactly one matching DynamoDB slot, optionally scoped to a doctor.
def find_slot(slot_id, doctor_id=None):
    kwargs={'FilterExpression':Attr('slotId').eq(str(slot_id)), 'ConsistentRead': True}
    if doctor_id is not None: kwargs['FilterExpression']=kwargs['FilterExpression'] & Attr('doctorId').eq(str(doctor_id))
    found=[]
    while True:
        r=slots.scan(**kwargs); found.extend(r.get('Items',[]))
        if not r.get('LastEvaluatedKey'): break
        kwargs['ExclusiveStartKey']=r['LastEvaluatedKey']
    if len(found)!=1: raise ApiError(404,'Slot not found or ambiguous')
    return found[0]

# Validate a reschedule request and start the Step Functions saga.
def reschedule_start(event,cid):
    patient=identity(event); appointment_id=(event.get('pathParameters') or {}).get('id') or (event.get('pathParameters') or {}).get('appointmentId')
    data=body(event); target_slot_id=str(data.get('slotId') or '')
    if not appointment_id or not target_slot_id: raise ApiError(400,'appointment id and target slotId are required')
    conn=db()
    try:
        with conn.cursor() as cur:
            # Lock the appointment row while validating reschedule eligibility.
            cur.execute("SELECT appointment_id,patient_id,doctor_id,slot_id,start_time_utc,status,reschedule_count FROM appointments WHERE appointment_id=%s FOR UPDATE",(appointment_id,)); ap=cur.fetchone()
            if not ap or str(ap['patient_id'])!=patient: raise ApiError(404,'Appointment not found')
            allowed, reason = reschedule_allowed(ap['status'], ap['reschedule_count'], ap['start_time_utc'].replace(tzinfo=dt.timezone.utc), now(), int(param('max-reschedules','2')), int(param('reschedule-cutoff-hours','6')))
            if not allowed: raise ApiError(409, {'NOT_CONFIRMED':'Only confirmed appointments can be rescheduled','LIMIT_REACHED':'Reschedule limit reached','CUTOFF_REACHED':'Rescheduling is closed within the cutoff'}[reason])
        if str(target_slot_id)==str(ap['slot_id']): raise ApiError(409,'Choose a different target slot')
        # Resolve both slots and protect waitlist-reserved capacity.
        target=find_slot(target_slot_id,ap['doctor_id']); original=find_slot(ap['slot_id'],ap['doctor_id'])
        require_open(target)
        public_claim_guard(target)
        target_start=dt.datetime.fromisoformat(str(target['startTimeUTC']).replace('Z','+00:00'))
        if target_start <= now(): raise ApiError(409,'Target slot is in the past')
        saga_id=uuid.uuid4().hex
        execution_input={'sagaId':saga_id,'appointmentId':int(appointment_id),'patientId':int(patient),'doctorId':int(ap['doctor_id']),'originalSlotId':str(ap['slot_id']),'originalSlotKey':original['slotKey'],'targetSlotKey':target['slotKey'],'targetSlotId':target_slot_id,'correlationId':cid}
        with conn.cursor() as cur:
            # Prevent multiple pending reschedule executions for one appointment.
            cur.execute("SELECT saga_id,status,execution_arn FROM reschedule_locks WHERE appointment_id=%s FOR UPDATE",(int(appointment_id),))
            lock=cur.fetchone()
            if lock and lock['status']=='PENDING':
                if lock.get('execution_arn'):
                    conn.commit()
                    return response(202,{'executionArn':lock['execution_arn'],'status':'PENDING','replayed':True},cid)
                raise ApiError(409,'A reschedule is already being started for this appointment')
            cur.execute("INSERT INTO reschedule_locks(appointment_id,saga_id,patient_id,execution_arn,status) VALUES(%s,%s,%s,NULL,'PENDING') ON DUPLICATE KEY UPDATE saga_id=VALUES(saga_id),patient_id=VALUES(patient_id),execution_arn=NULL,status='PENDING'",(int(appointment_id),saga_id,int(patient)))
        # Start the execution while the appointment row/lock row are still in this transaction.
        # The Saga's final RDS commit waits for this transaction; a crash before commit rolls the lock back,
        # causing the Saga's lock-ownership check to fail and compensation to restore any claimed seat.
        started=sf.start_execution(stateMachineArn=os.environ['RESCHEDULE_STATE_MACHINE_ARN'],name=f"rs-{appointment_id}-{saga_id[:16]}",input=json.dumps(execution_input))
        with conn.cursor() as cur:
            cur.execute("UPDATE reschedule_locks SET execution_arn=%s WHERE appointment_id=%s AND saga_id=%s AND status='PENDING'",(started['executionArn'],int(appointment_id),saga_id))
            if cur.rowcount!=1: raise RuntimeError('Could not persist reschedule execution ARN')
        conn.commit()
        return response(202,{'executionArn':started['executionArn'],'status':'PENDING'},cid)
    finally: conn.close()

# Return saga execution status after checking patient ownership.
def reschedule_status(event,cid):
    patient=identity(event); arn=(event.get('queryStringParameters') or {}).get('executionArn')
    if not arn: raise ApiError(400,'executionArn is required')
    result=sf.describe_execution(executionArn=arn); payload=json.loads(result.get('input') or '{}')
    if str(payload.get('patientId'))!=patient: raise ApiError(404,'Execution not found')
    return response(200,{'status':result['status'],'executionArn':arn,'output':result.get('output')},cid)

# Build the DynamoDB key for an idempotent saga step marker.
def saga_marker(saga_id, step):
    return {'PK':f'SAGA#{saga_id}','SK':f'STEP#{step}'}

# Execute a reschedule saga step or compensate for a failed workflow.
def saga_task(event,cid):
    op=event['operation']; d=event.get('detail',event); doctor=str(d['doctorId']); appointment=int(d['appointmentId']); saga=str(d.get('sagaId') or d.get('correlationId') or appointment)
    # Resolve a doctor's slot and surface lookup failures to Step Functions.
    def slot(slot_id):
        try:
            return find_slot(slot_id,doctor)
        except ApiError as exc:
            # Step Functions must observe a failed Task, not a successful Lambda HTTP 404 payload.
            raise RuntimeError(f'Saga slot lookup failed: {exc.message}') from exc
    # Check whether this saga step has already completed.
    def marker_exists(step):
        return bool(reschedule_saga.get_item(Key=saga_marker(saga,step),ConsistentRead=True).get('Item'))
    # Update a slot and record its saga marker in one transaction.
    def atomic_slot_step(step, key, update, condition, names, values, guard=None):
        if marker_exists(step): return
        try:
            ddb_client.transact_write_items(TransactItems=[
              {'Put':{'TableName':reschedule_saga.name,'Item':{'PK':{'S':f'SAGA#{saga}'},'SK':{'S':f'STEP#{step}'},'entityType':{'S':'SAGA_MARKER'},'ttlExpiresAt':{'N':str(ttl(86400*7))}},'ConditionExpression':'attribute_not_exists(PK)'}},
              {'Update':{'TableName':slots.name,'Key':{'doctorId':{'S':str(key['doctorId'])},'slotKey':{'S':str(key['slotKey'])}},'UpdateExpression':update,'ConditionExpression':condition,'ExpressionAttributeNames':names,'ExpressionAttributeValues':values}}
            ] + ([guard] if guard else []))
        except ClientError as exc:
            if exc.response['Error']['Code']=='TransactionCanceledException' and marker_exists(step): return
            raise
        current=slots.get_item(Key={'doctorId':str(key['doctorId']),'slotKey':str(key['slotKey'])},ConsistentRead=True).get('Item')
        if current and int(current.get('capacity',0))>0:
            metric('SlotUtilisationPercent',round((int(current.get('bookedCount',0))/int(current['capacity']))*100,2),unit='Percent')
    # Claim the new seat before releasing the original seat.
    if op=='claim_target':
        t=slot(d['targetSlotId']); d['targetSlotKey']=t['slotKey']
        if not marker_exists('CLAIM_TARGET'):
            require_open(t)
            guard, limit = public_claim_guard(t)
            atomic_slot_step('CLAIM_TARGET',{'doctorId':doctor,'slotKey':t['slotKey']},'SET bookedCount=bookedCount+:one,#v=#v+:one','#st=:available AND bookedCount=:booked AND #cap=:capacity AND #v=:version AND bookedCount < :limit AND '+('holdOfferId=:hold' if t.get('holdOfferId') else 'attribute_not_exists(holdOfferId)'),{'#v':'version','#st':'status','#cap':'capacity'},{':one':{'N':'1'},':available':{'S':'AVAILABLE'},':booked':{'N':str(t.get('bookedCount',0))},':capacity':{'N':str(t['capacity'])},':version':{'N':str(t['version'])},':limit':{'N':str(limit)},**({':hold':{'S':t['holdOfferId']}} if t.get('holdOfferId') else {})},guard)
        d['targetClaimed']=True; return d
    # Release the original seat using an idempotent slot update.
    if op=='release_original':
        orig=slot(d['originalSlotId']); d['originalSlotKey']=orig['slotKey']
        atomic_slot_step('RELEASE_ORIGINAL',{'doctorId':doctor,'slotKey':orig['slotKey']},'SET bookedCount=bookedCount-:one,#v=#v+:one','bookedCount >= :one',{'#v':'version'},{':one':{'N':'1'}})
        d['originalReleased']=True; return d
    # Commit the appointment change and outbox events in RDS.
    if op=='commit_appointment':
        conn=db()
        try:
            with conn.cursor() as cur:
                payload={'appointmentId':appointment,'patientId':d['patientId'],'doctorId':doctor,'slotId':d['targetSlotId'],'oldSlotId':d['originalSlotId'],'oldStartTimeUTC':find_slot(d['originalSlotId'],doctor)['startTimeUTC'],'startTimeUTC':find_slot(d['targetSlotId'],doctor)['startTimeUTC'],'eventId':f'RESCHEDULE#{saga}','correlationId':d.get('correlationId',cid)}
                try:
                    cur.execute("INSERT INTO event_outbox(event_id,aggregate_type,aggregate_id,event_type,payload,status) VALUES(%s,'APPOINTMENT',%s,'AppointmentRescheduled',%s,'PENDING')",(f"RESCHEDULE#{saga}",str(appointment),json.dumps(payload)))
                    freed_payload={'appointmentId':appointment,'patientId':d['patientId'],'doctorId':doctor,'slotId':d['originalSlotId'],'slotKey':d['originalSlotKey'],'correlationId':d.get('correlationId',cid)}
                    cur.execute("INSERT INTO event_outbox(event_id,aggregate_type,aggregate_id,event_type,payload,status) VALUES(%s,'SLOT',%s,'SlotSeatFreed',%s,'PENDING')",(f"RESCHEDULE_SLOT_FREED#{saga}",str(d['originalSlotId']),json.dumps(freed_payload)))
                except pymysql.err.IntegrityError:
                    # The same saga already committed; deterministic outbox identity makes retries idempotent.
                    conn.rollback(); return {**d,'committed':True,'replayed':True}
                t=find_slot(d['targetSlotId'],doctor)
                cur.execute("SELECT user_id FROM doctors WHERE user_id=%s LOCK IN SHARE MODE",(int(doctor),))
                require_open(t,conn)
                target_start=dt.datetime.fromisoformat(str(t['startTimeUTC']).replace('Z','+00:00')).replace(tzinfo=None)
                # Update the appointment and verify saga lock ownership.
                cur.execute("UPDATE appointments SET slot_id=%s,start_time_utc=%s,reschedule_count=reschedule_count+1 WHERE appointment_id=%s AND patient_id=%s AND status='CONFIRMED' AND reschedule_count < %s",(d['targetSlotId'],target_start,appointment,d['patientId'],int(param('max-reschedules','2'))))
                if cur.rowcount!=1: raise RuntimeError('Appointment update lost its condition')
                cur.execute("UPDATE reschedule_locks SET status='COMPLETED' WHERE appointment_id=%s AND saga_id=%s AND status='PENDING'",(appointment,saga))
                if cur.rowcount!=1: raise RuntimeError('Reschedule lock ownership was lost')
            conn.commit(); metric('ReschedulesSucceeded'); return {**d,'committed':True}
        except Exception: conn.rollback(); raise
        finally: conn.close()
    # Undo completed seat changes if the saga fails.
    if op=='compensate':
        # Marker reads make compensation safe even if a prior Lambda completed its write but timed out before returning.
        if marker_exists('RELEASE_ORIGINAL'):
            atomic_slot_step('COMPENSATE_RESTORE_ORIGINAL',{'doctorId':doctor,'slotKey':d['originalSlotKey']},'SET bookedCount=bookedCount+:one,#v=#v+:one,#st=:available','attribute_exists(slotKey)',{'#v':'version','#st':'status'},{':one':{'N':'1'},':available':{'S':'AVAILABLE'}})
        if marker_exists('CLAIM_TARGET'):
            atomic_slot_step('COMPENSATE_RELEASE_TARGET',{'doctorId':doctor,'slotKey':d['targetSlotKey']},'SET bookedCount=bookedCount-:one,#v=#v+:one','bookedCount >= :one',{'#v':'version'},{':one':{'N':'1'}})
        conn=db()
        try:
            with conn.cursor() as cur: cur.execute("UPDATE reschedule_locks SET status='FAILED' WHERE appointment_id=%s AND saga_id=%s AND status='PENDING'",(appointment,saga))
            conn.commit()
        finally: conn.close()
        log.error('Reschedule compensation completed appointmentId=%s sagaId=%s',appointment,saga); metric('ReschedulesCompensated')
        return {'compensated':True,'appointmentId':appointment}
    raise RuntimeError('Unknown saga operation')

OPERATIONS_EMAIL = 'medislot587@gmail.com'
OPERATIONS_ALARM_SUFFIXES = frozenset(['api-5xx', 'api-latency-p99', 'auth-validation-rejections', 'dynamodb-throttles', 'appointment-lambda-errors', 'dynamodb-write-throttles', 'rds-free-storage', 'milestone6-lambda-errors', 'reschedule-failures', 'reschedule-compensation', 'slot-conditional-failures', 'notification-send-unknown', 'appointment-dlq-depth', 'rds-cpu'])


# Send deduplicated operations emails for supported CloudWatch alarm transitions.
def notify_operations_alarm(event):
    """Handle native CloudWatch state-change events without patient notification side effects."""
    # Ignore events that are not native CloudWatch alarm transitions.
    if event.get('source') != 'aws.cloudwatch' or event.get('detail-type') != 'CloudWatch Alarm State Change':
        return {'ignored': True}
    detail = event.get('detail') or {}
    state = detail.get('state') or {}
    previous = detail.get('previousState') or {}
    value = state.get('value')
    environment = os.environ['ENVIRONMENT']
    name = detail.get('alarmName', '')
    if name not in {f'medislot-{environment}-{suffix}' for suffix in OPERATIONS_ALARM_SUFFIXES}:
        return {'ignored': True}
    if value not in ('ALARM', 'OK') or (value == 'OK' and previous.get('value') != 'ALARM'):
        return {'ignored': True}
    timestamp = state.get('timestamp')
    if not timestamp:
        raise ValueError('Alarm transition timestamp missing')
    alarm_arn = next((r for r in event.get('resources', []) if r.endswith(':alarm:' + name)), None)
    if not alarm_arn:
        raise ValueError('Alarm ARN missing')
    # Derive a stable dispatch key from the alarm transition.
    key = 'operations-alarm#' + hashlib.sha256(json.dumps([alarm_arn, value, timestamp]).encode()).hexdigest()
    reason = state.get('reason', 'Not supplied by CloudWatch')
    fields = [('Alarm', name), ('Environment', environment), ('State', value),
              ('Previous state', previous.get('value', 'Unknown')), ('Timestamp', timestamp),
              ('Region', event.get('region', 'Unknown')), ('Reason / threshold evaluation', reason)]
    subject = f'[{value}] MediSlot Operations - {name}'
    message = '\n'.join(f'{k}: {v}' for k, v in fields)
    markup = '<html><body><h2>' + html.escape(subject) + '</h2><table>' + ''.join(
        '<tr><th align="left">' + html.escape(k) + '</th><td>' + html.escape(str(v)) + '</td></tr>' for k,v in fields
    ) + '</table><p>Review the medislot-operations CloudWatch dashboard.</p></body></html>'
    if not claim_dispatch(key, 'OperationsAlarm' + value, OPERATIONS_EMAIL):
        return {'duplicate': True}
    try:
        ses.send_email(FromEmailAddress=OPERATIONS_EMAIL, Destination={'ToAddresses':[OPERATIONS_EMAIL]},
                       Content={'Simple':{'Subject':{'Data':subject,'Charset':'UTF-8'},'Body':{
                           'Text':{'Data':message,'Charset':'UTF-8'},'Html':{'Data':markup,'Charset':'UTF-8'}}}})
    except Exception as exc:
        # Do not resend an ambiguous SES request: it may already have been accepted.
        status = 'FAILED' if isinstance(exc, ClientError) and exc.response.get('ResponseMetadata', {}).get('HTTPStatusCode', 500) < 500 else 'UNKNOWN'
        dispatches.update_item(Key={'dispatchId':key}, UpdateExpression='SET #s=:s,lastError=:e',
                               ExpressionAttributeNames={'#s':'status'}, ExpressionAttributeValues={':s':status,':e':str(exc)[:500]})
        log.exception('Operations alarm email failed: %s', name)
        return {'sent':False,'status':status}
    dispatches.update_item(Key={'dispatchId':key}, UpdateExpression='SET #s=:s,sentAt=:t',
                           ExpressionAttributeNames={'#s':'status'}, ExpressionAttributeValues={':s':'SENT',':t':now().isoformat()})
    return {'sent':True}


# Route API requests and background events to the appropriate handler.
def lambda_handler(event, context):
    if event.get('source') == 'aws.cloudwatch' and event.get('detail-type') == 'CloudWatch Alarm State Change':
        return notify_operations_alarm(event)
    # Resolve the correlation ID for tracing across services.
    cid=(event.get('headers') or {}).get('X-Correlation-ID') or event.get('correlationId') or (event.get('detail') or {}).get('correlationId') or (event.get('requestContext') or {}).get('requestId') or getattr(context,'aws_request_id','system')
    op=event.get('operation') or event.get('detail-type')
    internal_operation = op in {'SlotSeatFreed','cleanup_blackout','expire_offers','reminder_dispatch','notify','claim_target','release_original','commit_appointment','compensate'}
    try:
        # Route background operations before HTTP requests.
        if op=='cleanup_blackout': return cleanup_blackout(event.get('detail',event))
        if op=='SlotSeatFreed': return {'promoted':promote(event.get('detail',event),cid)}
        if op=='expire_offers': return expire_offers(event,cid)
        if op=='reminder_dispatch': return reminder_dispatch(event,cid)
        if op=='notify': return notify(event,cid)
        if op in ('claim_target','release_original','commit_appointment','compensate'): return saga_task(event,cid)
        if op=='reschedule_status': return reschedule_status(event,cid)
        if op=='join': return join_waitlist(event,cid)
        if op=='leave': return leave_waitlist(event,cid)
        if op=='list': return list_waitlists(event,cid)
        if op=='accept': return accept_offer(event,cid)
        # Match API Gateway resources and HTTP methods.
        method=event.get('httpMethod'); resource=event.get('resource')
        if resource=='/slots/{slotId}/waitlist' and method=='GET': return doctor_slot_waitlist(event,cid)
        if resource=='/slots/{slotId}/waitlist' and method=='POST': return join_waitlist(event,cid)
        if resource=='/slots/{slotId}/waitlist' and method=='DELETE': return leave_waitlist(event,cid)
        if resource=='/patients/me/waitlists' and method=='GET': return list_waitlists(event,cid)
        if resource=='/waitlist-offers/{offerId}/accept' and method=='POST': return accept_offer(event,cid)
        if resource=='/appointments/{appointmentId}' and method=='PATCH': return reschedule_start(event,cid)
        if resource=='/reschedule-executions' and method=='GET': return reschedule_status(event,cid)
        return response(404,{'error':'Route not found'},cid)
    # Return HTTP errors for API calls; propagate worker failures.
    except ApiError as e:
        if internal_operation: raise
        return response(e.status,{'error':e.message},cid)
    except Exception:
        log.exception('Milestone6 handler failure correlationId=%s',cid)
        if internal_operation: raise
        return response(500,{'error':'Internal server error'},cid)
