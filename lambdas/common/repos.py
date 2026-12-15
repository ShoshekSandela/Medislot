"""Storage for waitlist entries, hold offers and the notification dispatch log.

Each repository has a DynamoDB implementation (production, existing tables from
data-stack.yaml) and an in-memory implementation with identical semantics
(tests). Conditional writes are what make offers exclusive and dispatch exactly once.
"""

import threading
from datetime import datetime, timedelta, timezone
import time

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

ACTIVE_WAITLIST_STATES = ("WAITING", "OFFERED")


def _is_conditional_failure(error):
    return error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class DynamoWaitlistRepo:
    def __init__(self, waitlist_table, offers_table):
        self.waitlist = waitlist_table
        self.offers = offers_table

    def put_waitlist(self, item):
        try:
            self.waitlist.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(patientId) AND attribute_not_exists(waitlistSortKey)",
            )
            return True
        except ClientError as error:
            if _is_conditional_failure(error):
                return False
            raise

    def waitlist_for_patient(self, patient_id):
        response = self.waitlist.query(KeyConditionExpression=Key("patientId").eq(str(patient_id)))
        return list(response.get("Items", []))

    def waiting_for_slot(self, slot_id):
        response = self.waitlist.query(
            IndexName="slot-queue-index",
            KeyConditionExpression=Key("slotId").eq(slot_id),
            FilterExpression=Attr("status").eq("WAITING"),
            ScanIndexForward=True,
        )
        return sorted(response.get("Items", []), key=lambda item: item["joinedAt"])

    def entries_for_slot(self, slot_id):
        rows, kwargs = [], {"IndexName": "slot-queue-index",
                            "KeyConditionExpression": Key("slotId").eq(slot_id)}
        while True:
            response = self.waitlist.query(**kwargs)
            rows.extend(response.get("Items", []))
            key = response.get("LastEvaluatedKey")
            if not key:
                break
            kwargs["ExclusiveStartKey"] = key
        return rows

    def pending_offers_for_slot(self, slot_id):
        rows, kwargs = [], {"IndexName": "slot-status-index",
                            "KeyConditionExpression": Key("slotId").eq(slot_id) & Key("offerStatus").eq("PENDING")}
        while True:
            response = self.offers.query(**kwargs)
            rows.extend(response.get("Items", []))
            key = response.get("LastEvaluatedKey")
            if not key:
                break
            kwargs["ExclusiveStartKey"] = key
        return rows

    def set_waitlist_status(self, patient_id, sort_key, expect, new):
        try:
            self.waitlist.update_item(
                Key={"patientId": str(patient_id), "waitlistSortKey": sort_key},
                UpdateExpression="SET #s = :new",
                ConditionExpression="#s = :expect",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":new": new, ":expect": expect},
            )
            return True
        except ClientError as error:
            if _is_conditional_failure(error):
                return False
            raise

    def put_offer(self, item):
        try:
            self.offers.put_item(Item=item, ConditionExpression="attribute_not_exists(offerId)")
            return True
        except ClientError as error:
            if _is_conditional_failure(error):
                return False
            raise

    def get_offer(self, offer_id):
        return self.offers.get_item(Key={"offerId": offer_id}, ConsistentRead=True).get("Item")

    def pending_offer_for_entry(self, patient_id, slot_id, waitlist_sort_key):
        """Return the live offer associated with one patient's OFFERED entry."""
        response = self.offers.query(
            IndexName="slot-status-index",
            KeyConditionExpression=Key("slotId").eq(slot_id) & Key("offerStatus").eq("PENDING"),
            FilterExpression=Attr("patientId").eq(str(patient_id))
                & Attr("waitlistSortKey").eq(waitlist_sort_key),
            ConsistentRead=False,
        )
        rows = response.get("Items", [])
        return rows[0] if rows else None

    def set_offer_status(self, offer_id, expect, new, extra=None):
        names = {"#s": "offerStatus"}
        values = {":new": new, ":expect": expect}
        sets = ["#s = :new"]
        for index, (name, value) in enumerate((extra or {}).items()):
            names[f"#x{index}"] = name
            values[f":x{index}"] = value
            sets.append(f"#x{index} = :x{index}")
        try:
            self.offers.update_item(
                Key={"offerId": offer_id},
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression="#s = :expect",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
            return True
        except ClientError as error:
            if _is_conditional_failure(error):
                return False
            raise

    def expired_pending_offers(self, now_epoch):
        # Full scan: acceptable at project scale. The sweeper runs every minute.
        response = self.offers.scan(
            FilterExpression=Attr("offerStatus").eq("PENDING") & Attr("expiresAt").lte(now_epoch)
        )
        return list(response.get("Items", []))


class MemoryWaitlistRepo:
    def __init__(self):
        self.lock = threading.Lock()
        self.waitlist = {}
        self.offers = {}

    def put_waitlist(self, item):
        with self.lock:
            key = (str(item["patientId"]), item["waitlistSortKey"])
            if key in self.waitlist:
                return False
            self.waitlist[key] = dict(item)
            return True

    def waitlist_for_patient(self, patient_id):
        with self.lock:
            return [dict(v) for (pid, _), v in self.waitlist.items() if pid == str(patient_id)]

    def waiting_for_slot(self, slot_id):
        with self.lock:
            rows = [dict(v) for v in self.waitlist.values()
                    if v["slotId"] == slot_id and v["status"] == "WAITING"]
        return sorted(rows, key=lambda item: item["joinedAt"])

    def entries_for_slot(self, slot_id):
        with self.lock:
            return [dict(v) for v in self.waitlist.values() if v["slotId"] == slot_id]

    def pending_offers_for_slot(self, slot_id):
        with self.lock:
            return [dict(v) for v in self.offers.values()
                    if v.get("slotId") == slot_id and v.get("offerStatus") == "PENDING"]

    def set_waitlist_status(self, patient_id, sort_key, expect, new):
        with self.lock:
            item = self.waitlist.get((str(patient_id), sort_key))
            if item is None or item["status"] != expect:
                return False
            item["status"] = new
            return True

    def put_offer(self, item):
        with self.lock:
            if item["offerId"] in self.offers:
                return False
            self.offers[item["offerId"]] = dict(item)
            return True

    def get_offer(self, offer_id):
        with self.lock:
            item = self.offers.get(offer_id)
            return dict(item) if item else None

    def pending_offer_for_entry(self, patient_id, slot_id, waitlist_sort_key):
        with self.lock:
            for item in self.offers.values():
                if (str(item.get("patientId")) == str(patient_id)
                        and item.get("slotId") == slot_id
                        and item.get("waitlistSortKey") == waitlist_sort_key
                        and item.get("offerStatus") == "PENDING"):
                    return dict(item)
        return None

    def set_offer_status(self, offer_id, expect, new, extra=None):
        with self.lock:
            item = self.offers.get(offer_id)
            if item is None or item["offerStatus"] != expect:
                return False
            item["offerStatus"] = new
            item.update(extra or {})
            return True

    def expired_pending_offers(self, now_epoch):
        with self.lock:
            return [dict(v) for v in self.offers.values()
                    if v["offerStatus"] == "PENDING" and v["expiresAt"] <= now_epoch]


IST_OFFSET = timedelta(hours=5, minutes=30)


def ist_iso(epoch):
    """Epoch seconds -> '2026-12-14T17:26:35+05:30'. One fixed format, so these
    strings sort (and compare) in time order, which the stale-claim check uses."""
    moment = datetime.fromtimestamp(int(epoch), tz=timezone.utc) + IST_OFFSET
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + "+05:30"


def dispatch_key(entry):
    """(recipient, dispatchSortKey) for an entry dict; a plain string is an old-style id."""
    if isinstance(entry, dict):
        return entry["recipient"], entry["dispatchSortKey"]
    return str(entry)


class DynamoDispatchLog:
    """Exactly-once claim per notification, laid out like the waitlist table.

    Key: recipient (e.g. patient-7) + dispatchSortKey
    (e.g. 2026-12-21T11:00:00+05:30#APPOINTMENT_BOOKED#appt-33#EVENT).
    Readable columns: eventType, appointmentId, patientId, doctorId, slotId,
    slotTime, claimedAt, expiresAt, status. ttl (epoch seconds) drives DynamoDB TTL.

    legacy_table is the previous log, checked read-only while switching tables
    so an email it already recorded is not sent again. legacy_key says how its
    rows are keyed: "dispatchId" (the original single-key layout) or
    "recipient" (this same layout, under another table name). A legacy table
    that has been deleted, or is no longer readable, is simply skipped: the
    check only matters for the minutes in which retries can still arrive.
    """

    STALE_AFTER_SECONDS = 300
    DETAIL_COLUMNS = ("eventType", "appointmentId", "patientId", "doctorId", "slotId", "slotTime",
                      "alarmName", "alarmState")

    LEGACY_UNAVAILABLE = {"ResourceNotFoundException", "AccessDeniedException"}

    def __init__(self, table, legacy_table=None, legacy_key="dispatchId"):
        self.table = table
        self.legacy_table = legacy_table
        self.legacy_key = legacy_key

    @staticmethod
    def _key(entry):
        recipient, sort_key = dispatch_key(entry)
        return {"recipient": recipient, "dispatchSortKey": sort_key}

    def _sent_under_legacy_key(self, entry, now_epoch):
        if self.legacy_table is None or not isinstance(entry, dict):
            return False
        if self.legacy_key == "recipient":
            key = self._key(entry)
        else:
            if not entry.get("legacyId"):
                return False
            key = {"dispatchId": entry["legacyId"]}
        try:
            row = self.legacy_table.get_item(Key=key, ConsistentRead=True).get("Item")
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in self.LEGACY_UNAVAILABLE:
                return False  # removed or no longer granted: nothing left to check
            raise
        if not row:
            return False
        if row.get("status") == "SENT":
            return True
        # A claim still in progress elsewhere: only a stale one may be taken over.
        claimed = row.get("claimedAt")
        if isinstance(claimed, str):
            return claimed > ist_iso(now_epoch - self.STALE_AFTER_SECONDS)
        return int(claimed or 0) > now_epoch - self.STALE_AFTER_SECONDS

    def claim(self, entry, now_epoch, ttl_epoch):
        if self._sent_under_legacy_key(entry, now_epoch):
            return False
        item = {**self._key(entry), "status": "PENDING", "claimedAt": ist_iso(now_epoch),
                "expiresAt": ist_iso(ttl_epoch), "ttl": int(ttl_epoch)}
        if isinstance(entry, dict):
            item.update({name: str(entry[name]) for name in self.DETAIL_COLUMNS
                         if entry.get(name) not in (None, "")})
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(recipient)")
            return True
        except ClientError as error:
            if not _is_conditional_failure(error):
                raise
        try:
            self.table.update_item(
                Key=self._key(entry),
                UpdateExpression="SET #s = :pending, claimedAt = :now",
                ConditionExpression="#s = :pending AND claimedAt <= :stale",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":pending": "PENDING", ":now": ist_iso(now_epoch),
                                           ":stale": ist_iso(now_epoch - self.STALE_AFTER_SECONDS)},
            )
            return True
        except ClientError as error:
            if _is_conditional_failure(error):
                return False
            raise

    def mark_sent(self, entry):
        self.table.update_item(
            Key=self._key(entry),
            UpdateExpression="SET #s = :sent",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":sent": "SENT"},
        )

    def release_claim(self, entry):
        """Remove a failed PENDING claim so the SQS retry can attempt delivery."""
        try:
            self.table.delete_item(
                Key=self._key(entry),
                ConditionExpression="#s = :pending",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":pending": "PENDING"},
            )
        except ClientError as error:
            if not _is_conditional_failure(error):
                raise


class MemoryDispatchLog:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}

    def claim(self, entry, now_epoch, ttl_epoch):
        key = dispatch_key(entry)
        with self.lock:
            row = self.rows.get(key)
            if row is None:
                self.rows[key] = {"status": "PENDING", "claimedAt": now_epoch,
                                  "entry": dict(entry) if isinstance(entry, dict) else entry}
                return True
            if row["status"] == "PENDING" and row["claimedAt"] <= now_epoch - DynamoDispatchLog.STALE_AFTER_SECONDS:
                row["claimedAt"] = now_epoch
                return True
            return False

    def mark_sent(self, entry):
        with self.lock:
            self.rows[dispatch_key(entry)]["status"] = "SENT"

    def release_claim(self, entry):
        key = dispatch_key(entry)
        with self.lock:
            row = self.rows.get(key)
            if row and row.get("status") == "PENDING":
                self.rows.pop(key, None)


def now_epoch():
    return int(time.time())
