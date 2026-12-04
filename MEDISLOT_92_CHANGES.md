# Medislot 92 — dedicated reschedule saga table

- New DynamoDB table: medislot-${Environment}-reschedule-saga, PK/SK strings, on-demand, encryption, PITR, TTL ttlExpiresAt.
- Milestone6 uses RESCHEDULE_SAGA_TABLE for marker reads and transactional marker puts only.
- Slot updates and waitlist guards remain in the same DynamoDB transaction.
- IAM grants GetItem and PutItem on the new table; deployment verifies table and TTL.
- Existing RDS schema and waitlist records are unchanged. Waitlist notices and deduplication records remain in the waitlist table.
- No migration: user reports development data cleared. Ensure no old executions/events remain.
- Local targeted tests: 29 passed. Live AWS deployment and integration tests not run.
- If specializations were truncated, reseed using the INSERT IGNORE statement in database/schema.sql before registering doctors.
