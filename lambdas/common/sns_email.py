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
_known = set()  # per-container cache of (topic, email) already ensured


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


def is_subscribed(sns, topic_arn, email):
    """True if the address already has an email subscription (confirmed or pending)."""
    email = normalise_email(email)
    paginator = sns.get_paginator("list_subscriptions_by_topic")
    for page in paginator.paginate(TopicArn=topic_arn):
        for item in page.get("Subscriptions", []):
            if item.get("Protocol") == "email" and normalise_email(item.get("Endpoint")) == email:
                return True
    return False


def ensure_subscription(sns, topic_arn, email, *, dispatch_log=None, now_epoch=0):
    """Subscribe ``email`` to ``topic_arn`` unless it already is. Safe to call often."""
    email = normalise_email(email)
    if not topic_arn or "@" not in email:
        return False
    cache_key = (topic_arn, email)
    if cache_key in _known:
        return False
    claim_id = f"SNS-SUBSCRIPTION#{topic_arn.rsplit(':', 1)[-1]}#{email}"
    if dispatch_log is not None and not dispatch_log.claim(claim_id, now_epoch, now_epoch + RECHECK_SECONDS):
        _known.add(cache_key)
        return False
    try:
        created = False
        if not is_subscribed(sns, topic_arn, email):
            subscribe(sns, topic_arn, email)
            created = True
        if dispatch_log is not None:
            dispatch_log.mark_sent(claim_id)
        _known.add(cache_key)
        return created
    except Exception:
        if dispatch_log is not None and hasattr(dispatch_log, "release_claim"):
            dispatch_log.release_claim(claim_id)
        raise


def sns_subject(text):
    """SNS subjects must be ASCII, single line and under 100 characters."""
    cleaned = (str(text).replace("–", "-").replace("—", "-")
               .replace("\r", " ").replace("\n", " "))
    cleaned = cleaned.encode("ascii", "ignore").decode("ascii").strip() or "MediSlot notification"
    return cleaned[:99]
