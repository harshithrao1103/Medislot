# MediSlot 79

Based on the uploaded Medislot (78).zip. Deploy security and application stacks through existing GitHub Actions. Existing SES sender variable and database schema are unchanged.

- Join/leave notices are persisted in the same DynamoDB transaction as the state change and published by the minute sweeper. Stable event IDs deduplicate dispatches. Delivery is asynchronous.
- Public capacity is total minus booked minus the greater of active queue count and one active hold. This conservatively protects FIFO across cancellation, expiry and promotion, while permitting genuinely surplus seats. One active offer per slot is retained. Normal booking and rescheduling check queue revision and slot snapshot atomically.
- Doctor profile and My Waitlists refresh every 30 seconds when idle; countdowns update every second. Offer acceptance is authenticated and checked server-side.
- HTML and text notifications, role-specific booking/rescheduling/cancellation wording, IST, names and available consultation/refund data. HTTPS portal links are optional via PORTAL_URL; existing deployed dashboard output is HTTP-only, so no insecure link is embedded by default.
- SES definite client failures are marked FAILED; uncertain outcomes remain UNKNOWN and are not automatically resent. No automatic retry of FAILED dispatches is implemented. Existing dispatch claims prevent duplicate sends, not guaranteed delivery.
- Interrupted offer acceptance after RDS commit is recoverable by retry or expiry sweep. An ambiguous claim without a committed RDS appointment is deliberately retained and logged for manual reconciliation rather than risking double allocation. Existing cross-store saga compensation and legacy counter discrepancies require live verification.
- Reminder identities include scheduled start time; rollout may produce a duplicate reminder for an appointment whose old-format reminder was already sent in the same five-minute window.
- Unit tests: 55 passed using bundled authorizer dependencies, dummy AWS credentials and no live AWS calls; four existing JWT short test-key warnings. Integration tests excluded. Jinja parsing and CloudFormation YAML parsing are local checks only, not deployed validation. Concurrency fake is not a real DynamoDB transaction test.

Before deployment: test in dev, including single/multi-seat cancellation, competing public bookings, two queued patients, expiry, leave during offer, acceptance and retry, reschedule compensation, and email delivery. Monitor notification failures and unresolved claims. No claim of production readiness until live tests pass.
