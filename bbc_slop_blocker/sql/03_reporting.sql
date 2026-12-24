CREATE VIEW v_catalogue AS
SELECT
    c.platform_key,
    p.platform_code,
    p.effect,
    c.subject_key,
    s.subject_code,
    s.subject_type,
    s.display_name,
    s.portfolio,
    t.target_key,
    t.target_uid,
    t.locator,
    t.native_id,
    CASE p.platform_code
        WHEN 'TIKTOK' THEN 'https://www.tiktok.com/@' || t.locator
        WHEN 'YOUTUBE' THEN 'https://www.youtube.com/channel/' || t.native_id
        ELSE 'https://' || t.locator || '/'
    END AS target_url,
    t.review_status,
    t.evidence_url,
    c.listed_date_key,
    t.valid_from_ms,
    (s.subject_type = 'PERSON') AS requires_blue_tick,
    e.pass_name,
    CASE
        WHEN e.subject_key IS NOT NULL THEN 'EXEMPT'
        WHEN t.review_status = 'RETIRED' THEN 'RETIRED'
        WHEN t.review_status = 'REVIEW'
        OR t.native_id IS NULL THEN 'REVIEW'
        WHEN s.subject_type = 'PERSON' THEN 'CHECK_BLUE_TICK'
        ELSE 'CHECK_ID'
    END AS next_step
FROM
    fact_catalogue c
    JOIN dim_target t USING (target_key)
    JOIN dim_subject s USING (subject_key)
    JOIN dim_platform p USING (platform_key)
    LEFT JOIN policy_exemption e USING (subject_key)
WHERE
    t.is_current = 1;

CREATE VIEW v_exemptions AS
SELECT
    s.subject_key,
    s.subject_code,
    s.display_name,
    e.pass_name,
    e.granted_date_key,
    count(c.target_key) AS current_targets
FROM
    policy_exemption e
    JOIN dim_subject s USING (subject_key)
    LEFT JOIN v_catalogue c USING (subject_key)
GROUP BY
    s.subject_key,
    s.subject_code,
    s.display_name,
    e.pass_name,
    e.granted_date_key;

CREATE VIEW v_block_candidates AS
SELECT
    *
FROM
    v_catalogue
WHERE
    next_step IN ('CHECK_BLUE_TICK', 'CHECK_ID');

CREATE VIEW v_undo_candidates AS
SELECT
    b.profile_key,
    b.original_action_key,
    b.blocked_ms,
    c.platform_key,
    c.platform_code,
    c.subject_key,
    c.display_name,
    c.target_key,
    c.target_uid,
    c.locator,
    c.native_id,
    c.target_url
FROM
    v_owned_blocks b
    JOIN v_catalogue c USING (target_uid, platform_key, subject_key, native_id);

CREATE VIEW v_hosts_entries AS
SELECT
    locator AS hostname,
    '0.0.0.0 ' || locator AS ipv4_line,
    ':: ' || locator AS ipv6_line
FROM
    v_block_candidates
WHERE
    platform_code = 'HOSTS'
ORDER BY
    locator;

CREATE VIEW v_run_stats AS
WITH
    totals AS (
        SELECT
            run_id,
            count(*) AS checked_count,
            sum(changed_count) AS changed_count,
            sum(outcome_key = 3) AS already_count,
            sum(outcome_key IN (4, 6)) AS failed_count,
            sum(outcome_key IN (1, 5)) AS unresolved_count,
            sum(net_change) AS net_change
        FROM
            fact_target_action
        GROUP BY
            run_id
    )
SELECT
    r.run_id,
    r.start_date_key,
    r.finish_date_key,
    r.profile_key,
    r.platform_key,
    r.operation_key,
    p.platform_code,
    o.operation_code,
    r.status,
    r.press_count,
    r.share_counts,
    r.duration_ms,
    coalesce(a.checked_count, 0) AS checked_count,
    coalesce(a.changed_count, 0) AS changed_count,
    coalesce(a.already_count, 0) AS already_count,
    coalesce(a.failed_count, 0) AS failed_count,
    coalesce(a.unresolved_count, 0) AS unresolved_count,
    coalesce(a.net_change, 0) AS net_change
FROM
    fact_run r
    JOIN dim_platform p USING (platform_key)
    JOIN dim_operation o USING (operation_key)
    LEFT JOIN totals a USING (run_id);

CREATE VIEW v_export_run AS
SELECT
    run_id AS receipt_id,
    start_date_key AS date_key,
    platform_key,
    operation_key,
    status,
    checked_count,
    changed_count,
    already_count,
    failed_count
FROM
    v_run_stats
WHERE
    share_counts = 1
    AND status <> 'OPEN'
    AND unresolved_count = 0;

CREATE TABLE fact_global_run (
    receipt_id TEXT NOT NULL PRIMARY KEY CHECK (
        length(receipt_id) = 32
        AND receipt_id NOT GLOB '*[^0-9a-f]*'
    ),
    date_key INTEGER NOT NULL REFERENCES dim_date CHECK (date_key > 0),
    platform_key INTEGER NOT NULL REFERENCES dim_platform,
    operation_key INTEGER NOT NULL REFERENCES dim_operation,
    status TEXT NOT NULL CHECK (status IN ('COMPLETE', 'PARTIAL', 'FAILED', 'CANCELLED')),
    checked_count INTEGER NOT NULL CHECK (checked_count >= 0),
    changed_count INTEGER NOT NULL CHECK (changed_count >= 0),
    already_count INTEGER NOT NULL CHECK (already_count >= 0),
    failed_count INTEGER NOT NULL CHECK (failed_count >= 0),
    CHECK (checked_count = changed_count + already_count + failed_count),
    CHECK (
        status <> 'COMPLETE'
        OR failed_count = 0
    )
) STRICT,
WITHOUT ROWID;

CREATE INDEX ix_global_day ON fact_global_run (date_key, platform_key, operation_key);

CREATE TRIGGER receipt_once BEFORE INSERT ON fact_global_run BEGIN
SELECT
    RAISE (ABORT, 'receipt_id reused with different results')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            fact_global_run g
        WHERE
            g.receipt_id = NEW.receipt_id
            AND (
                g.date_key <> NEW.date_key
                OR g.platform_key <> NEW.platform_key
                OR g.operation_key <> NEW.operation_key
                OR g.status <> NEW.status
                OR g.checked_count <> NEW.checked_count
                OR g.changed_count <> NEW.changed_count
                OR g.already_count <> NEW.already_count
                OR g.failed_count <> NEW.failed_count
            )
    );

SELECT
    RAISE (IGNORE)
WHERE
    EXISTS (
        SELECT
            1
        FROM
            fact_global_run
        WHERE
            receipt_id = NEW.receipt_id
    );

END;

CREATE VIEW v_global_daily AS
SELECT
    d.calendar_date,
    p.platform_code,
    p.effect,
    o.operation_code,
    count(*) AS button_presses,
    sum(g.status = 'COMPLETE') AS complete_runs,
    sum(g.status = 'PARTIAL') AS partial_runs,
    sum(g.status = 'FAILED') AS failed_runs,
    sum(g.status = 'CANCELLED') AS cancelled_runs,
    sum(g.checked_count) AS checked_count,
    sum(g.changed_count) AS changed_count,
    sum(g.already_count) AS already_count,
    sum(g.failed_count) AS failed_count
FROM
    fact_global_run g
    JOIN dim_date d USING (date_key)
    JOIN dim_platform p USING (platform_key)
    JOIN dim_operation o USING (operation_key)
GROUP BY
    d.calendar_date,
    p.platform_code,
    p.effect,
    o.operation_code;

CREATE VIEW v_quality_issues AS
SELECT
    'UNASSIGNED_VERSION' AS issue,
    t.target_uid AS object_id
FROM
    dim_target t
    LEFT JOIN fact_catalogue c USING (target_key)
WHERE
    c.target_key IS NULL
UNION ALL
SELECT
    'CURRENT_VERSION_COUNT',
    target_uid
FROM
    dim_target
GROUP BY
    target_uid
HAVING
    sum(is_current) <> 1
UNION ALL
SELECT
    'SCD2_GAP',
    old.target_uid
FROM
    dim_target old
WHERE
    old.valid_to_ms IS NOT NULL
    AND NOT EXISTS (
        SELECT
            1
        FROM
            dim_target n
        WHERE
            n.target_uid = old.target_uid
            AND n.valid_from_ms = old.valid_to_ms
    )
UNION ALL
SELECT
    'UNRESOLVABLE_UNDO',
    cast(b.original_action_key AS TEXT)
FROM
    v_owned_blocks b
WHERE
    NOT EXISTS (
        SELECT
            1
        FROM
            v_undo_candidates u
        WHERE
            u.original_action_key = b.original_action_key
    );

CREATE TABLE model_dictionary (object_name TEXT NOT NULL PRIMARY KEY, grain_or_purpose TEXT NOT NULL) STRICT,
WITHOUT ROWID;
