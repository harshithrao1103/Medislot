# MediSlot 81 — seat release and waitlist recovery

Base: uploaded Medislot (79).zip, which includes Medislot 80.

- Cancellation outbox rows now carry their own event ID and releaseVersion=2. Immediate patient cancellation and scheduled retry share that ID. A later cancellation after rescheduling no longer shares the old appointment-only marker.
- RESCHEDULE_SLOT_FREED events are notification-only: the reschedule saga already decremented the original slot in ReleaseOriginal. Existing pending reschedule events can publish without a second decrement.
- Historical cancellation events with zero bookedCount and no confirmed RDS appointments can be acknowledged using an atomic zero-count guard and event marker. No count is overwritten. A legacy completed appointment-only marker with a nonzero count is ambiguous and remains pending for manual reconciliation. Missing slots and other inconsistent records are not automatically repaired.
- Outbox orders by attempt count then creation time to avoid repeatedly failing rows starving fresh events.
- Existing FIFO promotion, independent offers, countdown and SES templates are unchanged. Existing minute sweeper retries waiting entries. WAITLIST_TABLE and relevant IAM ConditionCheckItem permissions are already present in the supplied templates.

## Deployment and recovery
Deploy the appointment API using the existing workflow. Do not run old and new dispatcher versions concurrently during migration. Check both appointment-api and milestone6 CloudWatch logs. Existing reservations remain untouched. For ambiguous legacy events, inspect the exact event payload, slot key, bookedCount, reservedCount, version, confirmed RDS appointments, pending reschedule locks and in-flight bookings/claims before any repair. Pause writers and scheduler before an operator-led repair; do not simply set bookedCount to a SQL count while requests are running. Previously published erroneous double releases cannot be reconstructed from the appointment-only marker. No automatic repair is attempted for those records. A fresh cancellation on a consistent slot is the recommended first live test.

Read-only SQL for diagnosis (use authorized database access):
```sql
SELECT event_id,event_type,payload,status,attempt_count,last_error
FROM event_outbox WHERE event_type='SlotSeatFreed' AND status='PENDING';
SELECT appointment_id,doctor_id,slot_id,status,reschedule_count
FROM appointments WHERE appointment_id IN (32,38,41);
SELECT appointment_id,status,slot_id FROM appointments
WHERE doctor_id=88 AND slot_id='<affected slot id>';
```
Inspect the exact DynamoDB slot with a consistent GetItem using doctorId and slotKey. Do not delete markers or reset counts blindly. The uploaded logs do not prove which appointment belongs to the reported patient.

## Verification
15 focused tests passed (7 new parameterized cases plus 8 existing); Python compilation passed. Full test collection blocked by missing bcrypt and pymysql. Tests use mocks/AST extraction, not live AWS. SES delivery and real concurrent booking/offer behavior require deployment verification. Existing reschedule saga releases inventory before committing RDS; its broader compensation/concurrency behavior is not redesigned here.
