-- artifax_agent/storage/schema.sql (SQLite WAL, synchronous=FULL)
CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT PRIMARY KEY,
    task_lock_digest    TEXT NOT NULL,
    task_spec_json      TEXT NOT NULL,
    budget_limits_json  TEXT NOT NULL,
    active_model_digest TEXT,
    current_cycle       INTEGER NOT NULL DEFAULT 0,
    fsm_state           TEXT NOT NULL,
    fsm_context_json    TEXT NOT NULL DEFAULT '{}',
    terminal_verdict    TEXT,
    started_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL,
    wall_clock_used_s   REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS cycles (
    run_id              TEXT NOT NULL,
    cycle_id            INTEGER NOT NULL,
    phase               TEXT NOT NULL,
    bottleneck_json     TEXT NOT NULL,
    proposal_hash       TEXT,
    proposal_json       TEXT,
    falsum_run_id       TEXT,
    falsum_verdict      TEXT,
    consistency_json    TEXT,
    committed_digest    TEXT,
    hypervolume         REAL,
    tokens_in           INTEGER NOT NULL DEFAULT 0,
    tokens_out          INTEGER NOT NULL DEFAULT 0,
    cost_usd            REAL NOT NULL DEFAULT 0.0,
    wall_clock_s        REAL NOT NULL DEFAULT 0.0,
    outcome             TEXT,
    completed_at_utc    TEXT,
    PRIMARY KEY (run_id, cycle_id)
);

CREATE TABLE IF NOT EXISTS model_snapshots (
    model_blake3        TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    snapshot_seq        INTEGER NOT NULL,
    parent_digest       TEXT,
    system_ir_json      TEXT NOT NULL,
    diff_parity_passed  INTEGER NOT NULL,
    created_cycle       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS refutations (
    entry_blake3        TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    cycle_id            INTEGER NOT NULL,
    vault_run_id        TEXT NOT NULL,
    vault_manifest_hash TEXT NOT NULL,
    subsystem_tag       TEXT NOT NULL,
    claim_expression    TEXT NOT NULL,
    witness_json        TEXT,
    mus_core_json       TEXT,
    domain_box_json     TEXT NOT NULL,
    proposal_fingerprint TEXT
);

CREATE TABLE IF NOT EXISTS budget_reservations (
    reservation_id      TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    cycle_id            INTEGER NOT NULL,
    scope               TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT '',
    model_id            TEXT NOT NULL,
    reserved_in         INTEGER NOT NULL,
    reserved_out        INTEGER NOT NULL,
    reserved_cost_usd   REAL NOT NULL,
    actual_in           INTEGER,
    actual_out          INTEGER,
    actual_cost_usd     REAL,
    status              TEXT NOT NULL, -- PENDING | COMMITTED | PROVIDER_ERROR | CANCELLED | CRASH_CHARGED
    falsum_invocation   TEXT,
    created_at_utc      TEXT NOT NULL,
    reconciled_at_utc   TEXT
);

CREATE TABLE IF NOT EXISTS pareto_frontier (
    run_id              TEXT NOT NULL,
    model_blake3        TEXT NOT NULL,
    point_idx           INTEGER NOT NULL,
    design_vars_json    TEXT NOT NULL,
    objectives_json     TEXT NOT NULL,
    slacks_json         TEXT NOT NULL,
    min_domain_margin   REAL NOT NULL,
    PRIMARY KEY (run_id, model_blake3, point_idx)
);

CREATE TABLE IF NOT EXISTS proposal_fingerprints (
    run_id              TEXT NOT NULL,
    cycle_id            INTEGER NOT NULL,
    fingerprint         TEXT NOT NULL,
    outcome             TEXT NOT NULL,
    PRIMARY KEY (run_id, cycle_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS diagnostics (
    run_id              TEXT NOT NULL,
    cycle_id            INTEGER NOT NULL,
    seq                 INTEGER NOT NULL,
    kind                TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    PRIMARY KEY (run_id, cycle_id, seq)
);

CREATE TABLE IF NOT EXISTS terminal_certificates (
    certificate_blake3  TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    kind                TEXT NOT NULL,
    payload_json        TEXT NOT NULL
);
