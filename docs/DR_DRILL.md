# Disaster Recovery Drill

## Overview

MediSlot has two persistent data stores that require recovery procedures:

| Store | Recovery mechanism | RPO | RTO target |
|---|---|---|---|
| RDS MySQL | Automated daily snapshots + continuous transaction-log backup (point-in-time restore) | 5 minutes | < 30 minutes |
| DynamoDB (all 6 tables) | Point-in-time recovery (PITR), enabled in `data-stack.yaml` | 35 seconds (continuous) | < 20 minutes |

---

## Prerequisites

- AWS CLI configured with an IAM identity that has `rds:RestoreDBInstanceToPointInTime` and `dynamodb:RestoreTableToPointInTime` permissions.
- The source RDS instance identifier (`medislot-dev-mysql`) and the DynamoDB table names.
- The target restore time (chosen as "five minutes before the drill starts" to prove recoverability of recent data).

---

## Procedure

### Step 1 — Record baseline

```bash
# Note current wall-clock time (this is T₀)
date -u

# Record the latest restorable time for RDS
aws rds describe-db-instances \
  --db-instance-identifier medislot-dev-mysql \
  --query 'DBInstances[0].LatestRestorableTime' \
  --output text

# Record the appointment count and latest appointment id from RDS
# (run via the application or a bastion with MySQL access)
# SELECT COUNT(*), MAX(appointment_id) FROM appointments;
# SELECT SUM(refund_amount) FROM refund_ledger;
```

Record these values in the Results table below before proceeding.

---

### Step 2 — Restore RDS to point in time

Choose `RESTORE_TO_TIME` as five minutes before T₀.

```bash
export RESTORE_TO_TIME="<T₀ minus 5 minutes in ISO-8601 UTC, e.g. 2026-11-25T10:00:00Z>"
export SOURCE_DB="medislot-dev-mysql"
export TARGET_DB="medislot-dev-mysql-dr-restore"

aws rds restore-db-instance-to-point-in-time \
  --source-db-instance-identifier "$SOURCE_DB" \
  --target-db-instance-identifier "$TARGET_DB" \
  --restore-time "$RESTORE_TO_TIME" \
  --db-instance-class db.t3.micro \
  --no-multi-az \
  --no-publicly-accessible

# Wait for the restore to complete (typically 10–20 minutes)
aws rds wait db-instance-available \
  --db-instance-identifier "$TARGET_DB"

echo "RDS restore complete at $(date -u)"
```

---

### Step 3 — Verify RDS restore

Connect to the restored instance and confirm the row counts match the baseline recorded in Step 1.

```sql
USE medislot;
SELECT COUNT(*), MAX(appointment_id) FROM appointments;
SELECT SUM(refund_amount) FROM refund_ledger;
```

The counts must match what was recorded at the restore point. Record the verified values and the wall-clock time in the Results table.

---

### Step 4 — Restore DynamoDB slots table to point in time

```bash
export SOURCE_TABLE="medislot-dev-slots"
export TARGET_TABLE="medislot-dev-slots-dr-restore"
export RESTORE_TO_TIME="<same ISO-8601 time as Step 2>"

aws dynamodb restore-table-to-point-in-time \
  --source-table-name "$SOURCE_TABLE" \
  --target-table-name "$TARGET_TABLE" \
  --restore-date-time "$RESTORE_TO_TIME"

# Wait for the table to become ACTIVE
aws dynamodb wait table-exists --table-name "$TARGET_TABLE"
echo "DynamoDB restore complete at $(date -u)"
```

Verify the restored table has the expected item count:

```bash
aws dynamodb describe-table \
  --table-name "$TARGET_TABLE" \
  --query 'Table.ItemCount'
```

---

### Step 5 — Measure and record

Record end time (T₁). The measured restore time is T₁ − T₀.

Clean up the restore instances after verification:

```bash
aws rds delete-db-instance \
  --db-instance-identifier medislot-dev-mysql-dr-restore \
  --skip-final-snapshot

aws dynamodb delete-table \
  --table-name medislot-dev-slots-dr-restore
```

---

## Results

| Item | Value |
|---|---|
| Drill start (T₀) | _not yet run_ |
| RDS restore-to time | _not yet run_ |
| RDS restore complete | _not yet run_ |
| RDS verification — appointment count | _not yet run_ |
| RDS verification — max appointment id | _not yet run_ |
| RDS verification — refund ledger total | _not yet run_ |
| DynamoDB restore complete | _not yet run_ |
| DynamoDB slot item count (restored) | _not yet run_ |
| Drill end (T₁) | _not yet run_ |
| **Measured restore time (T₁ − T₀)** | **_not yet run_** |
| Verification evidence | _none — drill not executed_ |

> **Instructions:** Replace every "_not yet run_" cell with the actual value after executing the drill. The drill is considered complete only when all cells are filled and the verification evidence column contains a screenshot or CLI output proving the data matched the restore point.
