PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS stream_cursor (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    stream_epoch  INTEGER NOT NULL DEFAULT 0,
    last_seq      INTEGER NOT NULL DEFAULT 0,
    last_tick     INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stream_packets (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    tick          INTEGER NOT NULL,
    kind          TEXT    NOT NULL,
    payload_json  TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_packets_kind_tick
    ON stream_packets (kind, tick DESC);

CREATE TABLE IF NOT EXISTS telemetry_history (
    tick                         INTEGER PRIMARY KEY,
    cash_usd                     REAL    NOT NULL,
    credit_debt                  REAL    NOT NULL DEFAULT 0.0,
    beamed_power_revenue_usd     REAL    NOT NULL DEFAULT 0.0,
    orbital_compute_revenue_usd  REAL    NOT NULL DEFAULT 0.0,
    home_spaceport_id            TEXT    NOT NULL DEFAULT '',
    home_weather_json            TEXT    NOT NULL DEFAULT '{}',
    in_transit_count             INTEGER NOT NULL DEFAULT 0,
    command_queue_len            INTEGER NOT NULL DEFAULT 0,
    assemblies_json              TEXT    NOT NULL DEFAULT '[]',
    recorded_at                  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS geoscan_cells (
    body_id            TEXT    NOT NULL,
    lat_deg            REAL    NOT NULL,
    lon_deg            REAL    NOT NULL,
    scanned_tick       INTEGER NOT NULL,
    noise_sigma        REAL    NOT NULL,
    grades_json        TEXT    NOT NULL,
    terrain_slope_deg  REAL    NOT NULL,
    boulder_hazard     REAL    NOT NULL,
    horizon_sun_mask   REAL    NOT NULL,
    co2_atm_available  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick)
);

CREATE TABLE IF NOT EXISTS assay_discoveries (
    node_id            TEXT    PRIMARY KEY,
    survey_level       INTEGER NOT NULL,
    direct_survey      INTEGER NOT NULL DEFAULT 0,
    revealed_json      TEXT    NOT NULL,
    discovered_quirk   TEXT,
    tick               INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS flight_logs (
    flight_id             TEXT    PRIMARY KEY,
    tick                  INTEGER NOT NULL,
    assembly_id           TEXT    NOT NULL,
    phase                 TEXT    NOT NULL,
    outcome               TEXT    NOT NULL,
    diagnostic            TEXT    NOT NULL,
    peak_q_pa             REAL,
    peak_g_load           REAL,
    achieved_apoapsis_m   REAL,
    achieved_periapsis_m  REAL,
    booster_recovered     INTEGER,
    payload_json          TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS action_receipts (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    tick          INTEGER NOT NULL,
    ok            INTEGER NOT NULL,
    summary       TEXT    NOT NULL,
    created_id    TEXT,
    command_id    TEXT,
    execute_tick  INTEGER,
    payload_json  TEXT    NOT NULL,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE TABLE IF NOT EXISTS order_fills (
    trade_id      TEXT    PRIMARY KEY,
    tick          INTEGER NOT NULL,
    node_id       TEXT    NOT NULL,
    commodity     TEXT    NOT NULL,
    buyer_id      TEXT    NOT NULL,
    seller_id     TEXT    NOT NULL,
    price         REAL    NOT NULL,
    quantity      REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS company_events (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    tick          INTEGER NOT NULL,
    severity      TEXT    NOT NULL,
    category      TEXT    NOT NULL,
    message       TEXT    NOT NULL,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE TABLE IF NOT EXISTS dm_inbox (
    msg_id        TEXT    PRIMARY KEY,
    tick          INTEGER NOT NULL,
    sender_id     TEXT    NOT NULL,
    topic         TEXT    NOT NULL,
    body          TEXT    NOT NULL,
    processed     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS workflows (
    workflow_id   TEXT    PRIMARY KEY,
    kind          TEXT    NOT NULL,
    state         TEXT    NOT NULL,
    spec_json     TEXT    NOT NULL,
    context_json  TEXT    NOT NULL DEFAULT '{}',
    last_error    TEXT,
    created_tick  INTEGER NOT NULL DEFAULT 0,
    updated_tick  INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS dispatched_batches (
    idempotency_key  TEXT    PRIMARY KEY,
    workflow_id      TEXT,
    tick_submitted   INTEGER NOT NULL,
    actions_json     TEXT    NOT NULL,
    response_json    TEXT    NOT NULL,
    created_at       TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS dsn_poll_ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint   TEXT    NOT NULL,
    is_full    INTEGER NOT NULL,
    tick       INTEGER NOT NULL,
    called_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS kv_cache (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS agent_decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tick          INTEGER NOT NULL,
    agent_name    TEXT    NOT NULL,
    trigger_kind  TEXT    NOT NULL,
    summary       TEXT    NOT NULL,
    details_json  TEXT    NOT NULL DEFAULT '{}',
    created_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Store-and-forward deep-space & off-pass command queue (light-lag & pass-window tracking)
CREATE TABLE IF NOT EXISTS queued_commands (
    command_id           TEXT    PRIMARY KEY,
    target_node          TEXT    NOT NULL,
    queued_tick          INTEGER NOT NULL,
    queued_for_pass_tick INTEGER NOT NULL,
    execute_tick         INTEGER NOT NULL,
    status               TEXT    NOT NULL DEFAULT 'QUEUED', -- 'QUEUED' | 'EXECUTED' | 'CANCELLED'
    summary              TEXT    NOT NULL DEFAULT '',
    updated_tick         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_queued_commands_node_status ON queued_commands(target_node, status);
