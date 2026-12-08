-- E4 决议：审计日志 = 哈希链 + 只追加权限
-- 应用账号只有 INSERT 与 SELECT；UPDATE/DELETE 被显式 REVOKE。
-- 篡改只能通过直接改数据文件，而那样哈希链会断（verify_chain 会报首个坏行）。

CREATE ROLE lab_app LOGIN PASSWORD 'lab_app_pass';

CREATE TABLE audit_log (
    id              BIGSERIAL PRIMARY KEY,
    ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
    request_id      TEXT        NOT NULL,
    actor           TEXT        NOT NULL,          -- 用户标识
    role            TEXT        NOT NULL,          -- RBAC 角色
    action          TEXT        NOT NULL,          -- chat.completions / admin.config ...
    model           TEXT        NOT NULL,
    prompt_tokens   INTEGER     NOT NULL DEFAULT 0,
    -- 输出用量与用量来源：没有这两列，台账只能结算一半，
    -- 也分不清某个数是上游说的还是字数估算出来的（决策 E13）。
    tokens_out      INTEGER     NOT NULL DEFAULT 0,
    tokens_source   TEXT        NOT NULL DEFAULT 'estimate',
    -- 计费四列（不进哈希：价目可配置，进哈希会让改价打断历史链）
    cost_micros        BIGINT  NOT NULL DEFAULT 0,
    price_in_micros    BIGINT  NOT NULL DEFAULT 0,
    price_out_micros   BIGINT  NOT NULL DEFAULT 0,
    cost_status        TEXT    NOT NULL DEFAULT 'not_billed',
    prompt_sha256   TEXT        NOT NULL,          -- 全文哈希（最小化：不存原文）
    prompt_excerpt  TEXT,                          -- 前 128 字，受 FULL_AUDIT_TEXT 控制
    prompt_text     TEXT,                          -- 全文，仅 FULL_AUDIT_TEXT=true 时有值
    output_text     TEXT,                          -- 全文，仅 FULL_AUDIT_TEXT=true 时有值
    output_sha256   TEXT,
    filter_verdict  TEXT,                          -- pass / blocked_input / blocked_output
    status          INTEGER,
    client_ip       INET,
    prev_hash       TEXT        NOT NULL,          -- 上一行的 row_hash（创世为 64 个 0）
    row_hash        TEXT        NOT NULL
);

CREATE INDEX idx_audit_ts     ON audit_log (ts DESC);
CREATE INDEX idx_audit_actor  ON audit_log (actor, ts DESC);
CREATE INDEX idx_audit_verdict ON audit_log (filter_verdict) WHERE filter_verdict <> 'pass';
-- 用量汇总：WHERE actor = ? AND ts BETWEEN ? 的路径
CREATE INDEX idx_audit_actor_ts ON audit_log (actor, ts);

-- 重投幂等（D105/D112）：队列是「至少一次」投递，同一条账可能被投两次。
-- 唯一索引让第二次插入直接失败，worker 把它当作「已入过链」确认掉。
-- 线上库执行前须先确认没有重复 request_id，否则建索引会失败。
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_request_id_uniq
    ON audit_log (request_id)
    WHERE request_id <> '';

-- 只追加：撤掉修改与删除能力
GRANT USAGE ON SCHEMA public TO lab_app;
GRANT SELECT, INSERT ON audit_log TO lab_app;
GRANT USAGE, SELECT ON SEQUENCE audit_log_id_seq TO lab_app;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM lab_app;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM PUBLIC;

-- 保留期策略（E3：默认 180 天）。删除动作由 DBA 走受控脚本，
-- 且必须重建哈希链锚点 —— 见 docs/04-sop/。
COMMENT ON TABLE audit_log IS 'append-only audit trail; retention 180d by policy';

-- 既有库升级（一次性）：
--   ALTER TABLE audit_log ADD COLUMN tokens_out integer NOT NULL DEFAULT 0;
--   ALTER TABLE audit_log ADD COLUMN tokens_source text NOT NULL DEFAULT 'estimate';
--   ALTER TABLE audit_log ADD COLUMN cost_micros bigint NOT NULL DEFAULT 0;
--   ALTER TABLE audit_log ADD COLUMN price_in_micros bigint NOT NULL DEFAULT 0;
--   ALTER TABLE audit_log ADD COLUMN price_out_micros bigint NOT NULL DEFAULT 0;
--   ALTER TABLE audit_log ADD COLUMN cost_status text NOT NULL DEFAULT 'not_billed';
-- 两列都参与 row_hash 计算；升级前写入的行不含这两个键，
-- 而 row_hash 是按「该行自己的键」算的，因此旧行仍能通过验链。
