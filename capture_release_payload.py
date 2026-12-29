import json
from types import SimpleNamespace
from lambdas.appointment import appointment as a

class CaptureClient:
    def __init__(self, real):
        self.real = real
    def transact_write_items(self, TransactItems):
        # Print the exact payload the Lambda sends, then stop before any write.
        with open("payload.json", "w") as f:
            json.dump({"TransactItems": TransactItems}, f, indent=2, default=str)
        print(json.dumps(TransactItems, indent=2, default=str))
        raise SystemExit("captured, nothing written")
    def __getattr__(self, name):
        return getattr(self.real, name)

a.dynamodb = SimpleNamespace(meta=SimpleNamespace(client=CaptureClient(a.dynamodb.meta.client)))

a.release_cancelled_seat_once(
    22, 2, "2026-12-04T09:00:00+05:30",
    "2#2#3#2026-12-04T09:00:00+05:30",
    cancellation_type="PATIENT",
)