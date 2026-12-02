"""Pure domain rules shared by the Milestone 6 Lambda and its unit tests."""

import datetime as dt  # Used for timestamp conversion and comparison
import hashlib  # Used to generate unique notification dispatch hashes


def fifo_waiting_entries(entries):
    """Return only waiting entries in deterministic FIFO order (timestamp + entry id)."""
    # Filter patients with WAITING status and sort by DynamoDB sort key (SK).
    # SK contains the joining timestamp and entry ID, ensuring FIFO ordering.
    return sorted((e for e in entries if e.get('status') == 'WAITING'), key=lambda e: e['SK'])


def offer_is_expired(expires_at, now):
    """Compare timezone-aware ISO timestamps; naive timestamps are rejected."""
    # Convert the ISO timestamp string into a datetime object (Z represents UTC).
    expiry = dt.datetime.fromisoformat(expires_at.replace('Z', '+00:00'))

    # Ensure both timestamps contain timezone information.
    if expiry.tzinfo is None or now.tzinfo is None:
        raise ValueError('Offer timestamps must be timezone-aware')

    # Return True if the offer has reached or exceeded its expiration time.
    return expiry <= now


def dispatch_id(event_identity, event_type, recipient_id):
    """Stable notification claim key; recipient-specific and event-specific."""
    # Combine event identity, event type and recipient ID into a single string.
    # Generate a deterministic 64-character SHA-256 hash for notification deduplication.
    # The same event and recipient always generate the same dispatch ID.
    return hashlib.sha256(f'{event_identity}#{event_type}#{recipient_id}'.encode()).hexdigest()


def reschedule_allowed(status, reschedule_count, start_time, now, max_count=2, cutoff_hours=6):
    """Return (allowed, reason) for frozen reschedule rules."""

    # Allow rescheduling only for confirmed appointments.
    if status != 'CONFIRMED':
        return False, 'NOT_CONFIRMED'

    # Reject rescheduling if the maximum limit of 2 has been reached.
    if int(reschedule_count) >= int(max_count):
        return False, 'LIMIT_REACHED'

    # Ensure both appointment start time and current time are timezone-aware.
    if start_time.tzinfo is None or now.tzinfo is None:
        raise ValueError('Reschedule timestamps must be timezone-aware')

    # Calculate the remaining time in seconds and compare it with the 6-hour cutoff.
    # Reject if fewer than 6 hours remain; exactly 6 hours is allowed.
    if (start_time - now).total_seconds() < int(cutoff_hours) * 3600:
        return False, 'CUTOFF_REACHED'

    # All validations passed; the appointment is eligible for rescheduling.
    return True, 'OK'