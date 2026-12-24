CREATE TABLE fact_run (
    run_id TEXT NOT NULL PRIMARY KEY CHECK (
        length(run_id) = 32
        AND run_id NOT GLOB '*[^0-9a-f]*'
    ),
    profile_key INTEGER NOT NULL REFERENCES dim_profile,
    platform_key INTEGER NOT NULL REFERENCES dim_platform,
    operation_key INTEGER NOT NULL REFERENCES dim_operation,
    started_ms INTEGER NOT NULL CHECK (started_ms >= 946684800000),
    finished_ms INTEGER CHECK (finished_ms >= started_ms),
    start_date_key INTEGER GENERATED ALWAYS AS (CAST(strftime('%Y%m%d', started_ms / 1000, 'unixepoch') AS INTEGER)) STORED NOT NULL REFERENCES dim_date,
    finish_date_key INTEGER GENERATED ALWAYS AS (
        CASE
            WHEN finished_ms IS NULL THEN 0
            ELSE CAST(strftime('%Y%m%d', finished_ms / 1000, 'unixepoch') AS INTEGER)
        END
    ) STORED NOT NULL REFERENCES dim_date,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'COMPLETE', 'PARTIAL', 'FAILED', 'CANCELLED')),
    share_counts INTEGER NOT NULL DEFAULT 0 CHECK (share_counts IN (0, 1)),
    press_count INTEGER GENERATED ALWAYS AS (1) STORED,
    duration_ms INTEGER GENERATED ALWAYS AS (finished_ms - started_ms) STORED,
    CHECK ((status = 'OPEN') = (finished_ms IS NULL)),
    UNIQUE (run_id, profile_key, platform_key, operation_key)
) STRICT,
WITHOUT ROWID;

CREATE UNIQUE INDEX ux_one_worker ON fact_run (profile_key, platform_key)
WHERE
    status = 'OPEN';

CREATE INDEX ix_run_day ON fact_run (start_date_key, platform_key, operation_key);

CREATE INDEX ix_run_receipts ON fact_run (finished_ms)
WHERE
    share_counts = 1;

CREATE TABLE fact_target_action (
    action_key INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    profile_key INTEGER NOT NULL REFERENCES dim_profile,
    platform_key INTEGER NOT NULL REFERENCES dim_platform,
    operation_key INTEGER NOT NULL REFERENCES dim_operation,
    subject_key INTEGER NOT NULL REFERENCES dim_subject,
    target_key INTEGER NOT NULL REFERENCES dim_target,
    outcome_key INTEGER NOT NULL REFERENCES dim_outcome,
    checked_ms INTEGER NOT NULL CHECK (checked_ms >= 946684800000),
    resolved_ms INTEGER CHECK (resolved_ms >= checked_ms),
    checked_date_key INTEGER GENERATED ALWAYS AS (CAST(strftime('%Y%m%d', checked_ms / 1000, 'unixepoch') AS INTEGER)) STORED NOT NULL REFERENCES dim_date,
    resolved_date_key INTEGER GENERATED ALWAYS AS (
        CASE
            WHEN resolved_ms IS NULL THEN 0
            ELSE CAST(strftime('%Y%m%d', resolved_ms / 1000, 'unixepoch') AS INTEGER)
        END
    ) STORED NOT NULL REFERENCES dim_date,
    observed_native_id TEXT NOT NULL,
    blue_tick_observed INTEGER CHECK (blue_tick_observed IN (0, 1)),
    before_blocked INTEGER NOT NULL CHECK (before_blocked IN (0, 1)),
    after_blocked INTEGER CHECK (after_blocked IN (0, 1)),
    reverses_action_key INTEGER REFERENCES fact_target_action,
    action_count INTEGER GENERATED ALWAYS AS (1) STORED,
    changed_count INTEGER GENERATED ALWAYS AS (outcome_key = 2) STORED,
    net_change INTEGER GENERATED ALWAYS AS (
        CASE
            WHEN outcome_key = 2 THEN after_blocked - before_blocked
            ELSE 0
        END
    ) STORED,
    duration_ms INTEGER GENERATED ALWAYS AS (resolved_ms - checked_ms) STORED,
    FOREIGN KEY (run_id, profile_key, platform_key, operation_key) REFERENCES fact_run (run_id, profile_key, platform_key, operation_key),
    FOREIGN KEY (target_key, subject_key, platform_key) REFERENCES fact_catalogue (target_key, subject_key, platform_key),
    UNIQUE (run_id, target_key),
    UNIQUE (run_id, observed_native_id),
    CHECK ((operation_key = 2) = (reverses_action_key IS NOT NULL)),
    CHECK ((outcome_key IN (1, 5)) = (resolved_ms IS NULL)),
    CHECK ((outcome_key IN (1, 5)) = (after_blocked IS NULL)),
    CHECK ((outcome_key = 3) = (before_blocked = (operation_key = 1))),
    CHECK (
        after_blocked IS NULL
        OR (
            outcome_key = 2
            AND after_blocked <> before_blocked
        )
        OR (
            outcome_key IN (3, 4)
            AND after_blocked = before_blocked
        )
        OR (
            outcome_key = 6
            AND operation_key = 1
            AND before_blocked = 0
            AND after_blocked = 1
        )
    )
) STRICT;

CREATE UNIQUE INDEX ux_reverse_once ON fact_target_action (reverses_action_key)
WHERE
    reverses_action_key IS NOT NULL
    AND outcome_key <> 4;

CREATE INDEX ix_action_owner ON fact_target_action (profile_key, platform_key, observed_native_id, operation_key, outcome_key);

CREATE INDEX ix_action_day ON fact_target_action (checked_date_key, platform_key, operation_key, outcome_key);

CREATE INDEX ix_action_target ON fact_target_action (target_key, subject_key);

CREATE INDEX ix_action_subject ON fact_target_action (subject_key, checked_date_key);

CREATE INDEX ix_action_open ON fact_target_action (run_id)
WHERE
    outcome_key IN (1, 5);

CREATE VIEW v_owned_blocks AS
SELECT
    b.action_key AS original_action_key,
    b.profile_key,
    b.platform_key,
    b.subject_key,
    t.target_uid,
    b.observed_native_id AS native_id,
    b.resolved_ms AS blocked_ms
FROM
    fact_target_action b
    JOIN dim_target t ON t.target_key = b.target_key
WHERE
    b.operation_key = 1
    AND b.outcome_key = 2
    AND NOT EXISTS (
        SELECT
            1
        FROM
            fact_target_action u
        WHERE
            u.reverses_action_key = b.action_key
            AND u.outcome_key <> 4
    )
    AND NOT EXISTS (
        SELECT
            1
        FROM
            fact_target_action n
        WHERE
            n.profile_key = b.profile_key
            AND n.platform_key = b.platform_key
            AND n.observed_native_id = b.observed_native_id
            AND n.operation_key = 1
            AND n.outcome_key = 2
            AND n.action_key > b.action_key
    );

CREATE TRIGGER run_open BEFORE INSERT ON fact_run BEGIN
SELECT
    RAISE (ABORT, 'start a new run with a fresh run_id in OPEN state')
WHERE
    NEW.status <> 'OPEN'
    OR EXISTS (
        SELECT
            1
        FROM
            fact_run
        WHERE
            run_id = NEW.run_id
            OR (
                profile_key = NEW.profile_key
                AND platform_key = NEW.platform_key
                AND status = 'OPEN'
            )
    );

SELECT
    RAISE (ABORT, 'run precedes the last completed run')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            fact_run
        WHERE
            profile_key = NEW.profile_key
            AND platform_key = NEW.platform_key
            AND finished_ms > NEW.started_ms
    );

END;

CREATE TRIGGER run_finish BEFORE
UPDATE ON fact_run BEGIN
SELECT
    RAISE (ABORT, 'only an open run can be finalised, once')
WHERE
    OLD.status <> 'OPEN'
    OR NEW.status = 'OPEN'
    OR NEW.run_id <> OLD.run_id
    OR NEW.profile_key <> OLD.profile_key
    OR NEW.operation_key <> OLD.operation_key
    OR NEW.platform_key <> OLD.platform_key
    OR NEW.started_ms <> OLD.started_ms
    OR NEW.share_counts <> OLD.share_counts;

SELECT
    RAISE (ABORT, 'resolve all actions before finalising the run')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            fact_target_action
        WHERE
            run_id = OLD.run_id
            AND (
                resolved_ms IS NULL
                OR resolved_ms > NEW.finished_ms
            )
    );

SELECT
    RAISE (ABORT, 'a complete run cannot contain failed actions')
WHERE
    NEW.status = 'COMPLETE'
    AND EXISTS (
        SELECT
            1
        FROM
            fact_target_action
        WHERE
            run_id = OLD.run_id
            AND outcome_key IN (4, 6)
    );

END;

CREATE TRIGGER action_reserve BEFORE INSERT ON fact_target_action BEGIN
SELECT
    RAISE (ABORT, 'a new action must be pending or an observed no-op')
WHERE
    NEW.outcome_key NOT IN (1, 3);

SELECT
    RAISE (ABORT, 'duplicate action or native identity within a run')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            fact_target_action a
        WHERE
            a.action_key = NEW.action_key
            OR (
                a.run_id = NEW.run_id
                AND (
                    a.target_key = NEW.target_key
                    OR a.observed_native_id = NEW.observed_native_id
                )
            )
    );

SELECT
    RAISE (ABORT, 'profile, platform, time or operation disagree with the open run')
WHERE
    NOT EXISTS (
        SELECT
            1
        FROM
            fact_run r
        WHERE
            r.run_id = NEW.run_id
            AND r.status = 'OPEN'
            AND r.profile_key = NEW.profile_key
            AND r.platform_key = NEW.platform_key
            AND r.operation_key = NEW.operation_key
            AND NEW.checked_ms >= r.started_ms
    );

SELECT
    RAISE (ABORT, 'target must be current with matching platform, subject and live native ID')
WHERE
    NOT EXISTS (
        SELECT
            1
        FROM
            dim_target t
            JOIN fact_catalogue c USING (target_key)
        WHERE
            t.target_key = NEW.target_key
            AND t.is_current = 1
            AND t.valid_from_ms <= NEW.checked_ms
            AND c.subject_key = NEW.subject_key
            AND c.platform_key = NEW.platform_key
            AND t.native_id = NEW.observed_native_id
            AND (
                NEW.operation_key = 2
                OR t.review_status = 'APPROVED'
            )
    );

SELECT
    RAISE (ABORT, 'protected subject')
WHERE
    NEW.operation_key = 1
    AND EXISTS (
        SELECT
            1
        FROM
            policy_exemption
        WHERE
            subject_key = NEW.subject_key
    );

SELECT
    RAISE (ABORT, 'record whether a personal account showed a blue tick')
WHERE
    NEW.operation_key = 1
    AND NEW.blue_tick_observed IS NULL
    AND EXISTS (
        SELECT
            1
        FROM
            dim_subject
        WHERE
            subject_key = NEW.subject_key
            AND subject_type = 'PERSON'
    );

SELECT
    RAISE (ABORT, 'undo requires an outstanding change owned by this profile')
WHERE
    NEW.operation_key = 2
    AND NOT EXISTS (
        SELECT
            1
        FROM
            v_owned_blocks b
            JOIN dim_target t ON t.target_uid = b.target_uid
        WHERE
            b.original_action_key = NEW.reverses_action_key
            AND b.profile_key = NEW.profile_key
            AND b.platform_key = NEW.platform_key
            AND b.subject_key = NEW.subject_key
            AND b.native_id = NEW.observed_native_id
            AND t.target_key = NEW.target_key
            AND b.blocked_ms <= NEW.checked_ms
    );

END;

CREATE TRIGGER action_resolve BEFORE
UPDATE ON fact_target_action BEGIN
SELECT
    RAISE (ABORT, 'only reconcile a pending or uncertain action')
WHERE
    OLD.outcome_key NOT IN (1, 5)
    OR NEW.outcome_key NOT IN (2, 4, 5, 6)
    OR OLD.outcome_key = NEW.outcome_key
    OR NEW.action_key <> OLD.action_key
    OR NEW.run_id <> OLD.run_id
    OR NEW.profile_key <> OLD.profile_key
    OR NEW.platform_key <> OLD.platform_key
    OR NEW.operation_key <> OLD.operation_key
    OR NEW.subject_key <> OLD.subject_key
    OR NEW.target_key <> OLD.target_key
    OR NEW.checked_ms <> OLD.checked_ms
    OR NEW.observed_native_id <> OLD.observed_native_id
    OR NEW.blue_tick_observed IS NOT OLD.blue_tick_observed
    OR NEW.before_blocked <> OLD.before_blocked
    OR NEW.reverses_action_key IS NOT OLD.reverses_action_key
    OR NOT EXISTS (
        SELECT
            1
        FROM
            fact_run
        WHERE
            run_id = OLD.run_id
            AND status = 'OPEN'
    );

END;

CREATE TRIGGER no_rekey_pending BEFORE
UPDATE ON dim_target WHEN EXISTS (
    SELECT
        1
    FROM
        fact_target_action a
    WHERE
        a.target_key = OLD.target_key
        AND (
            a.resolved_ms IS NULL
            OR a.resolved_ms > NEW.valid_to_ms
        )
) BEGIN
SELECT
    RAISE (ABORT, 'new boundary conflicts with activity');

END;
