# Operations alarm email notifications

All 14 existing alarms are routed from the default EventBridge bus to the existing Milestone 6 Lambda and SES. Sender and recipient: medislot587@gmail.com. ALARM and recovery (ALARM to OK) only. Existing IAM SES and DynamoDB permissions are reused. Dispatch claims suppress duplicate transitions; ambiguous SES failures are not automatically resent. Inspect notification-dispatch records and Lambda logs for failures. No dashboard or threshold changes.

Deploy through the existing pipeline. Verify SES identity in the deployment region, then use a controlled CloudWatch SetAlarmState test on a development alarm and check the mailbox and dispatch record. CloudWatch may immediately reevaluate the alarm. Restore normal monitoring after testing. No SNS is used by design.
