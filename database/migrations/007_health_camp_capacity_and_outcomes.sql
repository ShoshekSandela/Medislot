-- Explicit appointment outcomes.
-- Run once against the existing MediSlot database before deploying the updated Lambdas.

-- Health Camp capacity is stored on consultation_types.capacity.
ALTER TABLE appointments
    ADD COLUMN outcome_at_ist DATETIME NULL AFTER status;
