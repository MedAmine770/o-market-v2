-- Lets one job fail to settle without holding up the others, and bounds how long
-- its credits can stay in escrow (docs/DESIGN.md §5.2). Only adds columns, so the
-- previous version of the code keeps working on this schema.
ALTER TABLE jobs
    ADD COLUMN settle_failures integer NOT NULL DEFAULT 0,  -- in a row
    ADD COLUMN failing_since timestamptz,  -- the first of them
    ADD COLUMN retry_after timestamptz;
