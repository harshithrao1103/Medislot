# Blackout / waitlist integration

- Doctor blackout creation invokes a cleanup worker; the minute sweeper also retries active waitlist cleanup. Deletion checks cleanup before reopening inventory.
- Cancellation atomically transitions WAITING/OFFERED entries, releases holds, decrements the patient counter, removes dedup guard and records a durable email event. Slot queue counts are derived from active entries, not a stored slot counter.
- Confirmed appointments are retained. Public slot API excludes blackout dates. Booking, join, promotion, offer acceptance and reschedule target checks use RDS blackout dates in IST. Shared/exclusive doctor row locks coordinate blackout changes with key operations.
- Existing slot reconciliation and cancellation logic retained. Historical cancelled entries remain visible as cancelled, without active controls. No new email transport introduced.
- Deploy IAM and application stacks and updated Lambda/dashboard code together. Existing minute sweeper delivers durable notices; cleanup and email delivery are asynchronous after creation.
- Local targeted tests: 31 passed; Python compilation passed. Full test collection blocked by missing bcrypt in the execution environment. No live AWS deployment, end-to-end email, concurrency load test or CloudFormation deployment validation performed. A stuck in-progress claim may require existing recovery before blackout removal succeeds. Review and test in dev before production.
- Archive omits Git history, local dependency environments, caches and malformed duplicate diagnostic filenames; source and deployment workflows retained.
