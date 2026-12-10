-- Remove the unused per-session capacity override table.
-- Health Camp capacity is stored on consultation_types and copied to DynamoDB slots.
DROP TABLE IF EXISTS slot_capacity_overrides;
