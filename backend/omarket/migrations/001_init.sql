-- Accounts, the credit ledger, hosts and jobs. The ledger rules are enforced
-- here, not only in code (docs/DESIGN.md §6): a bug fails instead of corrupting.

CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL,
    password_hash text,  -- NULL: can't log in (the demo hosts' owner)
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_idx ON users (lower(email));

CREATE TABLE sessions (
    token_hash bytea PRIMARY KEY,
    user_id    uuid NOT NULL REFERENCES users (id),
    expires_at timestamptz NOT NULL
);

CREATE TABLE accounts (
    id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind    text NOT NULL CHECK (kind IN ('user', 'escrow', 'mint')),
    user_id uuid UNIQUE REFERENCES users (id),
    balance bigint NOT NULL DEFAULT 0,
    -- Only mint may go negative, so credits can only enter through it and the
    -- total across all accounts is always zero.
    CONSTRAINT balance_not_negative CHECK (kind = 'mint' OR balance >= 0),
    CONSTRAINT user_accounts_have_a_user CHECK ((kind = 'user') = (user_id IS NOT NULL))
);
INSERT INTO accounts (id, kind) VALUES
    ('00000000-0000-0000-0000-000000000001', 'mint'),
    ('00000000-0000-0000-0000-000000000002', 'escrow');
CREATE UNIQUE INDEX one_system_account_per_kind ON accounts (kind) WHERE kind <> 'user';

CREATE TABLE hosts (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL REFERENCES users (id),
    name       text NOT NULL,
    node_id    text NOT NULL UNIQUE,
    token_hash bytea NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE jobs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id          uuid NOT NULL REFERENCES users (id),
    kind             text NOT NULL CHECK (kind IN ('python', 'image')),
    image            text NOT NULL,
    command          text[] NOT NULL,
    max_runtime_s    integer NOT NULL CHECK (max_runtime_s > 0),
    hold             bigint NOT NULL CHECK (hold > 0),
    state            text NOT NULL DEFAULT 'pending_submit',
    reason           text NOT NULL DEFAULT '',
    exit_code        integer,
    orch_job_id      text UNIQUE,
    attempt          integer NOT NULL DEFAULT 0,
    host_id          uuid REFERENCES hosts (id),
    cancel_requested boolean NOT NULL DEFAULT false,
    started_at       timestamptz,  -- when the backend first saw this attempt running
    ended_at         timestamptz,
    cost             bigint CHECK (cost >= 0 AND cost <= hold),
    settled_at       timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX jobs_user_idx ON jobs (user_id, created_at DESC);
CREATE INDEX jobs_host_idx ON jobs (host_id, created_at DESC);
CREATE INDEX jobs_unsettled_idx ON jobs (created_at) WHERE settled_at IS NULL;

-- What a host delivered for one attempt. A sealed attempt has its final logs and
-- output stored; only the accepted attempt's is ever served or paid for.
CREATE TABLE job_attempts (
    job_id         uuid NOT NULL REFERENCES jobs (id),
    attempt        integer NOT NULL,
    logs_truncated boolean NOT NULL DEFAULT false,
    output_bytes   bigint,
    sealed_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, attempt)
);

CREATE TABLE ledger_txns (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            text NOT NULL,
    job_id          uuid REFERENCES jobs (id),
    idempotency_key text NOT NULL UNIQUE,  -- each movement happens exactly once
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ledger_entries (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    txn_id     uuid NOT NULL REFERENCES ledger_txns (id),
    account_id uuid NOT NULL REFERENCES accounts (id),
    amount     bigint NOT NULL CHECK (amount <> 0)
);
CREATE INDEX ledger_entries_account_idx ON ledger_entries (account_id, id DESC);
CREATE INDEX ledger_entries_txn_idx ON ledger_entries (txn_id);

-- Every transaction sums to zero, checked at commit, once all its entries exist.
CREATE FUNCTION ledger_txn_balances() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT sum(amount) FROM ledger_entries WHERE txn_id = NEW.txn_id) <> 0 THEN
        RAISE EXCEPTION 'ledger transaction % does not sum to zero', NEW.txn_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER ledger_entries_balance
    AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_txn_balances();

-- History can't be edited.
CREATE FUNCTION ledger_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the ledger is append-only' USING ERRCODE = 'restrict_violation';
END $$;
CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION ledger_is_append_only();
CREATE TRIGGER ledger_entries_no_truncate BEFORE TRUNCATE ON ledger_entries
    FOR EACH STATEMENT EXECUTE FUNCTION ledger_is_append_only();
CREATE TRIGGER ledger_txns_append_only BEFORE UPDATE OR DELETE ON ledger_txns
    FOR EACH ROW EXECUTE FUNCTION ledger_is_append_only();
CREATE TRIGGER ledger_txns_no_truncate BEFORE TRUNCATE ON ledger_txns
    FOR EACH STATEMENT EXECUTE FUNCTION ledger_is_append_only();
