# MediSlot

Doctor appointment booking and management platform — AWS-native cloud application.

Built as a capstone project demonstrating concurrency-safe booking, distributed saga transactions, event-driven notifications, and production-grade observability on AWS.

---

## Submission note

> **Status:** All seven milestones implemented and committed.
> Replace the placeholder URLs below with the actual deployed values before demo.

| Item | Value |
|---|---|
| Web app URL (EC2) | `http://<WebElasticIp>` ← replace with frontend-stack output `DashboardUrl` |
| API base URL | `https://<ApiId>.execute-api.ap-southeast-2.amazonaws.com/dev` ← replace with application-stack output `ApiBaseUrl` |
| AWS region | `ap-southeast-2` |
| Environment | `dev` |

---

## Architecture

See `docs/MediSlot AWS Architecture Diagram.png` and `docs/MediSlot Milestone 1 Design Document.docx`.

**Core services:** API Gateway · Lambda · RDS MySQL · DynamoDB · Step Functions · EventBridge · SQS · SNS · EC2 · S3 · SSM Parameter Store · CloudWatch · EventBridge Scheduler

---

## Mandatory test results summary

| Test | Requirement | Result |
|---|---|---|
| Concurrency | 20+ simultaneous bookings at a capacity-3 slot; exactly 3 succeed | See `docs/` test report |
| Idempotency | Same `Idempotency-Key` replayed; exactly one appointment created | See `docs/` test report |
| Reschedule saga | Forced release failure; patient holds exactly one appointment | See `docs/` test report |
| Waitlist exclusivity | One freed seat, three waitlisted patients; only one live offer at any moment | See `docs/` test report |

Run the integration scripts in `scripts/` against the deployed API to reproduce these results.

---

## Deliverables index

| # | Deliverable | Location |
|---|---|---|
| 1 | GitHub repository | This repository |
| 2 | Architecture diagram | `docs/MediSlot AWS Architecture Diagram.png` |
| 3 | Data model document | `docs/MediSlot Milestone 1 Design Document.docx` |
| 4 | Concurrency design note | `docs/MediSlot Milestone 1 Design Document.docx` |
| 5 | Timezone design note | `docs/MediSlot Milestone 1 Design Document.docx` |
| 6 | API documentation | `postman/` collections and environments |
| 7 | Test report | `tests/` and `scripts/test_booking_*.py` |
| 8 | Deployment runbook | `docs/RUNBOOK.md` |
| 9 | DR drill record | `docs/DR_DRILL.md` |
| 10 | Cost review | `docs/COST_REVIEW.md` |
| 11 | Walkthrough demo | Prepared separately |

---

## Repository structure

```
cloudformation/   CloudFormation stacks (network, data, iam, application, frontend, monitoring, messaging)
database/         RDS schema and migrations
docs/             Design documents, runbook, DR drill, cost review, observability notes
frontend/         Flask web application (doctor + patient portals)
lambdas/          All Lambda handlers (auth, authorizer, doctor, patient, appointment, reschedule,
                  waitlist, hold_offers, notification, reminder, no_show, slot_materializer)
scripts/          Deployment helpers and mandatory integration test scripts
statemachines/    Step Functions reschedule saga ASL definition
tests/            Unit and integration test suites (86 tests passing)
```

---

## Running tests locally

```bash
pip install -r requirements.txt
python -m pytest tests/ -q
```
