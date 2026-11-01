-- 业务表：会话元信息、全量消息、上传登记、轨迹事件（ADR-023）
--
-- 为什么消息单独一张表而不是只靠 checkpointer：
--   回看要**全量**（用户翻历史时不该只看到最近 8 轮），模型上下文要**窗口**
--   （几十轮工具输出会直接把 token 预算烧光）。两者的生命周期不同，必须分账。
--
-- 全部 IF NOT EXISTS：启动时无条件执行一次，多进程同时启动由
-- pg_advisory_xact_lock(hashtext('sandbox_agent.schema')) 串行化（见 pg.py）。

CREATE TABLE IF NOT EXISTS sessions (
  id         text        PRIMARY KEY CHECK (length(id) <= 255),  -- 同时是 checkpointer 的 thread_id
  title      text        NOT NULL DEFAULT '',
  turns      integer     NOT NULL DEFAULT 0,   -- 界面口径：提问次数（含失败轮；续写/返工不算）
  turn_seq   integer     NOT NULL DEFAULT 0,   -- 轨迹口径：含失败轮的自增序号
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- 老库迁移：CREATE TABLE IF NOT EXISTS 不会给已存在的表加列，必须单独 ALTER（ADR-024）。
-- owner 为 NULL = 启用登录之前创建的老会话，对所有登录用户可见
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS owner text;

-- 左侧栏只列"问过话"的会话，和 store.list_records 的既有语义一致
CREATE INDEX IF NOT EXISTS sessions_list_idx
  ON sessions (updated_at DESC, id DESC) WHERE turns > 0;

-- 登录启用后的列表查询：按归属过滤 + 最近活动排序
CREATE INDEX IF NOT EXISTS sessions_owner_list_idx
  ON sessions (owner, updated_at DESC, id DESC) WHERE turns > 0;

-- Web 登录账号（ADR-024）。存 pg_enabled 时由 ensure_schema 建表；
-- pg_setup_on_start=0 的部署要由 DBA 一并预建这张表，漏了会让登录/注册 500
CREATE TABLE IF NOT EXISTS users (
  username      text        PRIMARY KEY CHECK (length(username) <= 64),
  password_hash text        NOT NULL,           -- pbkdf2_sha256$迭代$盐$哈希（auth.py）
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS session_messages (
  seq         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id  text        NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  turn_id     integer     NOT NULL DEFAULT 0,
  message_id  text,
  type        text        NOT NULL,
  turn_start  boolean     NOT NULL DEFAULT false,  -- 真实提问=true（伪人类消息为 false）
  payload     jsonb       NOT NULL,                -- messages_to_dict([message])[0]
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS session_messages_thread_idx ON session_messages (session_id, seq);
-- 幂等写入的兜底：同一轮重试、persist 重复调用都不会插出第二份
CREATE UNIQUE INDEX IF NOT EXISTS session_messages_msgid_idx
  ON session_messages (session_id, message_id) WHERE message_id IS NOT NULL;
-- 老会话播种时按"倒数第 N 个真实提问"定位窗口起点
CREATE INDEX IF NOT EXISTS session_messages_turn_idx
  ON session_messages (session_id, seq) WHERE turn_start;

CREATE TABLE IF NOT EXISTS uploads (
  session_id text        NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  name       text        NOT NULL,
  size_bytes bigint      NOT NULL DEFAULT 0,
  -- 老会话的 state.json 里只有 16 位前缀（session.py 写的是 sha256[:16]），
  -- 所以判重/回收一律用 left(sha256, 16) 比较，别直接等值比
  sha256     text        NOT NULL DEFAULT '',
  origin     text        NOT NULL DEFAULT 'upload',  -- upload | export
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (session_id, name)
);

CREATE INDEX IF NOT EXISTS uploads_sha_idx ON uploads (left(sha256, 16));

CREATE TABLE IF NOT EXISTS trace_events (
  seq        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id text        NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  ts         timestamptz NOT NULL,
  event      text        NOT NULL,
  turn_id    integer,
  payload    jsonb       NOT NULL
);

CREATE INDEX IF NOT EXISTS trace_events_session_idx ON trace_events (session_id, seq);
CREATE INDEX IF NOT EXISTS trace_events_event_idx   ON trace_events (session_id, event, ts);
