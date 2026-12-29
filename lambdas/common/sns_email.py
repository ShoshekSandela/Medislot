"""Per-person email delivery through Amazon SNS.

How it works
------------
* Every patient/doctor email address is subscribed to its role topic
  (patient topic or doctor topic) with a filter policy::

      {"recipient": ["<lower-case email>"]}

* Each notification is published with the message attribute
  ``recipient = <lower-case email>``, so SNS delivers it to that one person
  only. A changed email address simply stops matching the old subscription.

* Subscriptions are created automatically: at registration, and lazily before
  the first notification for existing users. AWS then sends the person a
  one-time "Confirm subscription" email; delivery starts once they click it.
  (SNS requires that confirmation; it cannot be skipped in code.)
"""

import json
import logging

logger = logging.getLogger(__name__)

# SNS deletes an unconfirmed subscription after 3 days. Re-checking after that
# re-sends the confirmation email to people who have not confirmed yet.
RECHECK_SECONDS = 3 * 24 * 60 * 60
_known = set()  # per-container cache of confirmed (topic, email) subscriptions
_requested = set()  # subscriptions requested by this container but not yet confirmed


def normalise_email(email):
    return str(email or "").strip().lower()


def filter_policy(email):
    return json.dumps({"recipient": [normalise_email(email)]})


def subscribe(sns, topic_arn, email):
    """Create the filtered email subscription (AWS sends the confirmation email)."""
    email = normalise_email(email)
    if not topic_arn or "@" not in email:
        return None
    result = sns.subscribe(
        TopicArn=topic_arn,
        Protocol="email",
        Endpoint=email,
        Attributes={"FilterPolicy": filter_policy(email), "FilterPolicyScope": "MessageAttributes"},
        ReturnSubscriptionArn=True,
    )
    logger.info("SNS email subscription requested topic=%s recipient=%s", topic_arn.rsplit(":", 1)[-1], email)
    return result.get("SubscriptionArn")


class SubscriptionPendingError(RuntimeError):
    """Raised when SNS has not confirmed an email endpoint yet.

    The caller must not mark the notification as delivered. For SQS-triggered
    notifications this exception makes the record retryable; after the user
    confirms the SNS email, a retry can publish the appointment notification.
    """


def subscription_status(sns, topic_arn, email):
    """Return the matching email SubscriptionArn, or None when absent.

    SNS represents an unconfirmed email subscription with the literal
    SubscriptionArn ``PendingConfirmation``.
    """
    email = normalise_email(email)
    paginator = sns.get_paginator("list_subscriptions_by_topic")
    for page in paginator.paginate(TopicArn=topic_arn):
        for item in page.get("Subscriptions", []):
            if item.get("Protocol") == "email" and normalise_email(item.get("Endpoint")) == email:
                return item.get("SubscriptionArn")
    return None


def is_subscribed(sns, topic_arn, email):
    """True only when the matching email subscription is confirmed."""
    arn = subscription_status(sns, topic_arn, email)
    return bool(arn and arn != "PendingConfirmation")


def ensure_subscription(sns, topic_arn, email, *, dispatch_log=None, now_epoch=0):
    """Ensure a confirmed endpoint exists before allowing notification publish.

    Creating an SNS email subscription only sends a confirmation request. It
    does not authorize delivery. Never treat PendingConfirmation as success
    and never cache it as a completed subscription.

    Return value: True only when this container previously requested the
    subscription and now observes it confirmed; False when it was already
    confirmed (or already verified in this container). A False return does
    not mean the recipient is unsubscribed: callers may publish whenever this
    function returns normally without raising SubscriptionPendingError.
    """
    email = normalise_email(email)
    if not topic_arn or "@" not in email:
        raise ValueError("A valid SNS topic ARN and recipient email are required")
    cache_key = (topic_arn, email)
    # Always read SNS rather than trusting the local cache: a recipient may
    # unsubscribe, or an administrator may remove the subscription, while a
    # Lambda execution environment remains warm.
    arn = subscription_status(sns, topic_arn, email)
    if arn is None:
        # Avoid issuing duplicate Subscribe calls while SNS is propagating a
        # just-created subscription. The next invocation will re-check SNS.
        if cache_key not in _requested:
            subscribe(sns, topic_arn, email)
            _requested.add(cache_key)
        raise SubscriptionPendingError(
            f"SNS confirmation required for {email}; confirmation email requested"
        )
    if arn == "PendingConfirmation":
        _requested.add(cache_key)
        raise SubscriptionPendingError(
            f"SNS subscription for {email} is pending confirmation"
        )

    # Existing confirmed subscriptions are valid, but are not newly ensured.
    # Return True only when this container previously requested the subscription
    # and has now observed the recipient's confirmation. Callers must rely on
    # the confirmed status (not this return value) to decide whether to publish.
    newly_confirmed = cache_key in _requested
    _requested.discard(cache_key)
    _known.add(cache_key)
    return newly_confirmed

def sns_subject(text):
    """SNS subjects must be ASCII, single line and under 100 characters."""
    cleaned = (str(text).replace("–", "-").replace("—", "-")
               .replace("\r", " ").replace("\n", " "))
    cleaned = cleaned.encode("ascii", "ignore").decode("ascii").strip() or "MediSlot notification"
    return cleaned[:99]
