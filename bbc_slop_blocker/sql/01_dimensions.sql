PRAGMA application_id = 1112755266;

PRAGMA user_version = 2;

PRAGMA foreign_keys = ON;

PRAGMA recursive_triggers = ON;

PRAGMA journal_mode = DELETE;

PRAGMA synchronous = FULL;

CREATE TABLE dim_date (
    date_key INTEGER PRIMARY KEY,
    calendar_date TEXT UNIQUE,
    calendar_year INTEGER,
    quarter_number INTEGER,
    month_number INTEGER,
    month_name TEXT,
    day_of_month INTEGER,
    iso_week_year INTEGER,
    iso_week INTEGER,
    iso_weekday INTEGER,
    day_name TEXT,
    is_weekend INTEGER,
    CHECK (
        (
            date_key = 0
            AND calendar_date IS NULL
        )
        OR (
            date_key > 0
            AND calendar_date IS NOT NULL
            AND date_key IS CAST(strftime('%Y%m%d', calendar_date) AS INTEGER)
        )
    )
) STRICT;

CREATE TABLE dim_platform (
    platform_key INTEGER PRIMARY KEY,
    platform_code TEXT NOT NULL UNIQUE,
    platform_name TEXT NOT NULL,
    effect TEXT NOT NULL CHECK (effect IN ('ACCOUNT_BLOCK', 'LOCAL_CHANNEL_FILTER', 'LOCAL_HOSTS_FILE'))
) STRICT;

CREATE TABLE dim_operation (
    operation_key INTEGER PRIMARY KEY,
    operation_code TEXT NOT NULL UNIQUE,
    button_label TEXT NOT NULL,
    desired_blocked INTEGER NOT NULL UNIQUE CHECK (desired_blocked IN (0, 1))
) STRICT;

CREATE TABLE dim_outcome (
    outcome_key INTEGER PRIMARY KEY,
    outcome_code TEXT NOT NULL UNIQUE,
    definition TEXT NOT NULL
) STRICT;

INSERT INTO
    dim_platform
VALUES
    (1, 'TIKTOK', 'TikTok', 'ACCOUNT_BLOCK'),
    (2, 'YOUTUBE', 'YouTube', 'LOCAL_CHANNEL_FILTER'),
    (3, 'HOSTS', 'Windows hosts', 'LOCAL_HOSTS_FILE');

INSERT INTO
    dim_operation
VALUES
    (1, 'BLOCK', 'Auto block all', 1),
    (2, 'UNDO', 'Unblock (undo)', 0);

INSERT INTO
    dim_outcome
VALUES
    (1, 'PENDING', 'Intent committed. Reconcile actual state before any retry.'),
    (2, 'CHANGED', 'The intended transition was observed and confirmed.'),
    (3, 'ALREADY_SET', 'Already in the requested state. No change made.'),
    (4, 'FAILED', 'The worker confirmed no transition occurred.'),
    (5, 'UNCERTAIN', 'The external result is unknown. Reconcile before retrying.'),
    (
        6,
        'UNATTRIBUTED',
        'A block was observed after interruption and its ownership is unproven. Never issue Undo.'
    );

CREATE TABLE dim_profile (
    profile_key INTEGER PRIMARY KEY,
    shell_ref TEXT NOT NULL CHECK (
        length(shell_ref) = 32
        AND shell_ref NOT GLOB '*[^0-9a-f]*'
    ),
    profile_ref TEXT NOT NULL CHECK (
        length(profile_ref) = 64
        AND profile_ref NOT GLOB '*[^0-9a-f]*'
    ),
    UNIQUE (shell_ref, profile_ref)
) STRICT;

CREATE TABLE dim_subject (
    subject_key INTEGER PRIMARY KEY,
    subject_code TEXT NOT NULL UNIQUE CHECK (
        length(subject_code) > 0
        AND subject_code = upper(subject_code)
    ),
    subject_type TEXT NOT NULL CHECK (subject_type IN ('SERVICE', 'PROGRAMME', 'PERSON')),
    display_name TEXT NOT NULL COLLATE NOCASE CHECK (length(trim(display_name)) > 0),
    portfolio TEXT NOT NULL CHECK (length(trim(portfolio)) > 0),
    UNIQUE (subject_type, display_name)
) STRICT;

CREATE TABLE policy_exemption (
    subject_key INTEGER PRIMARY KEY REFERENCES dim_subject,
    pass_name TEXT NOT NULL CHECK (length(trim(pass_name)) > 0),
    granted_date_key INTEGER NOT NULL REFERENCES dim_date CHECK (granted_date_key > 0)
) STRICT;

CREATE TABLE dim_target (
    target_key INTEGER PRIMARY KEY,
    target_uid TEXT NOT NULL CHECK (length(trim(target_uid)) BETWEEN 1 AND 80),
    locator TEXT NOT NULL COLLATE NOCASE CHECK (
        length(locator) BETWEEN 1 AND 253
        AND locator = trim(locator)
        AND locator NOT GLOB '*[^a-zA-Z0-9._-]*'
    ),
    native_id TEXT CHECK (
        native_id IS NULL
        OR (
            length(native_id) BETWEEN 1 AND 160
            AND native_id NOT GLOB '*[^a-zA-Z0-9._-]*'
        )
    ),
    review_status TEXT NOT NULL CHECK (review_status IN ('REVIEW', 'APPROVED', 'RETIRED')),
    evidence_url TEXT NOT NULL CHECK (
        evidence_url GLOB 'https://?*'
        AND instr(evidence_url, ' ') = 0
    ),
    valid_from_ms INTEGER NOT NULL CHECK (valid_from_ms BETWEEN 946684800000 AND 4133980799999),
    valid_to_ms INTEGER CHECK (
        valid_to_ms > valid_from_ms
        AND valid_to_ms <= 4133980800000
    ),
    is_current INTEGER GENERATED ALWAYS AS (valid_to_ms IS NULL) STORED,
    CHECK (
        review_status <> 'APPROVED'
        OR native_id IS NOT NULL
    ),
    UNIQUE (target_uid, valid_from_ms)
) STRICT;

CREATE UNIQUE INDEX ux_current_target ON dim_target (target_uid)
WHERE
    valid_to_ms IS NULL;

CREATE INDEX ix_target_locator ON dim_target (locator, valid_to_ms);

CREATE INDEX ix_target_native ON dim_target (native_id)
WHERE
    native_id IS NOT NULL;

CREATE TABLE fact_catalogue (
    target_key INTEGER PRIMARY KEY REFERENCES dim_target,
    subject_key INTEGER NOT NULL REFERENCES dim_subject,
    platform_key INTEGER NOT NULL REFERENCES dim_platform,
    listed_date_key INTEGER NOT NULL REFERENCES dim_date CHECK (listed_date_key > 0),
    UNIQUE (target_key, subject_key, platform_key)
) STRICT;

CREATE INDEX ix_catalogue_subject ON fact_catalogue (subject_key, platform_key);

CREATE INDEX ix_catalogue_platform ON fact_catalogue (platform_key, listed_date_key);

CREATE TRIGGER target_new_version BEFORE INSERT ON dim_target BEGIN
SELECT
    RAISE (ABORT, 'open a current version, then close it before replacing')
WHERE
    NEW.valid_to_ms IS NOT NULL
    OR EXISTS (
        SELECT
            1
        FROM
            dim_target
        WHERE
            target_key = NEW.target_key
            OR (
                target_uid = NEW.target_uid
                AND (
                    valid_to_ms IS NULL
                    OR valid_to_ms > NEW.valid_from_ms
                )
            )
    );

SELECT
    RAISE (ABORT, 'a bound native ID cannot change or be discarded')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            dim_target
        WHERE
            target_uid = NEW.target_uid
            AND native_id IS NOT NULL
            AND native_id IS NOT NEW.native_id
    );

END;

CREATE TRIGGER target_close_only BEFORE
UPDATE ON dim_target WHEN OLD.valid_to_ms IS NOT NULL
OR NEW.valid_to_ms IS NULL
OR NEW.target_key <> OLD.target_key
OR NEW.target_uid <> OLD.target_uid
OR NEW.valid_from_ms <> OLD.valid_from_ms
OR NEW.native_id IS NOT OLD.native_id
OR NEW.locator COLLATE BINARY <> OLD.locator
OR NEW.review_status <> OLD.review_status
OR NEW.evidence_url <> OLD.evidence_url BEGIN
SELECT
    RAISE (ABORT, 'close the SCD2 row and append a new version');

END;

CREATE TRIGGER target_no_delete BEFORE DELETE ON dim_target BEGIN
SELECT
    RAISE (ABORT, 'retire targets through a new version');

END;

CREATE TRIGGER catalogue_validate BEFORE INSERT ON fact_catalogue BEGIN
SELECT
    RAISE (ABORT, 'invalid version, date or duplicate catalogue row')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            fact_catalogue
        WHERE
            target_key = NEW.target_key
    )
    OR NOT EXISTS (
        SELECT
            1
        FROM
            dim_target t
        WHERE
            t.target_key = NEW.target_key
            AND t.is_current = 1
            AND NEW.listed_date_key = CAST(strftime('%Y%m%d', t.valid_from_ms / 1000, 'unixepoch') AS INTEGER)
    );

SELECT
    RAISE (ABORT, 'subject and platform must follow the target identity')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            dim_target n
            JOIN dim_target h ON h.target_uid = n.target_uid
            JOIN fact_catalogue c ON c.target_key = h.target_key
        WHERE
            n.target_key = NEW.target_key
            AND (
                c.platform_key <> NEW.platform_key
                OR c.subject_key <> NEW.subject_key
            )
    );

SELECT
    RAISE (ABORT, 'native ID already bound to another target or locator in use')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            dim_target n
            JOIN dim_target h ON (
                n.native_id = h.native_id
                OR (
                    n.locator = h.locator
                    AND h.is_current = 1
                    AND h.review_status <> 'RETIRED'
                    AND n.review_status <> 'RETIRED'
                )
            )
            JOIN fact_catalogue c ON c.target_key = h.target_key
        WHERE
            n.target_key = NEW.target_key
            AND h.target_uid <> n.target_uid
            AND c.platform_key = NEW.platform_key
    );

SELECT
    RAISE (ABORT, 'bad platform locator or native identifier')
WHERE
    EXISTS (
        SELECT
            1
        FROM
            dim_target t
        WHERE
            t.target_key = NEW.target_key
            AND CASE NEW.platform_key
                WHEN 1 THEN length(locator) > 24
                OR locator LIKE '%.'
                OR instr(locator, '-') > 0
                OR native_id GLOB '*[^0-9]*'
                WHEN 2 THEN native_id IS NOT NULL
                AND (
                    length(native_id) <> 24
                    OR native_id NOT GLOB 'UC*'
                    OR instr(native_id, '.') > 0
                )
                WHEN 3 THEN native_id IS NOT lower(locator)
                OR locator GLOB '*[^a-z0-9.-]*'
                OR locator NOT GLOB '*.*'
                OR locator GLOB '[.-]*'
                OR locator GLOB '*[.-]'
                OR instr(locator, '..') > 0
                OR instr(locator, '-.') > 0
                OR instr(locator, '.-') > 0
                OR locator NOT GLOB '*.[a-z]*'
                ELSE 1
            END
    );

SELECT
    RAISE (ABORT, 'hosts entries must represent services')
WHERE
    NEW.platform_key = 3
    AND NOT EXISTS (
        SELECT
            1
        FROM
            dim_subject s
        WHERE
            s.subject_key = NEW.subject_key
            AND s.subject_type = 'SERVICE'
    );

END;
