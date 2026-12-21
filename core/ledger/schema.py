"""Each profile owns a separate SQLite file. Order numbers are scoped to a trading day."""
ORDER_SOURCE_COLUMN = """order_source TEXT GENERATED ALWAYS AS (
 CASE WHEN intent_id IS NULL THEN '계좌주 수동 매매' ELSE '에이전트 주문' END
) VIRTUAL"""

VALID_ATTRIBUTIONS = frozenset({"AGENT", "MANUAL_OWNER", "UNCLASSIFIED"})


async def ensure_order_source(conn):
    """table_xinfo includes generated columns. Existing order rows need no rewrite."""
    async with conn.execute("PRAGMA table_xinfo(broker_orders)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    if columns and "order_source" not in columns:
        await conn.execute(f"ALTER TABLE broker_orders ADD COLUMN {ORDER_SOURCE_COLUMN}")

    async with conn.execute("PRAGMA table_xinfo(ledger_checks)") as cur:
        check_cols = {row[1] for row in await cur.fetchall()}
    if check_cols:
        if "pages" not in check_cols:
            await conn.execute("ALTER TABLE ledger_checks ADD COLUMN pages INTEGER NOT NULL DEFAULT 1")
        if "complete" not in check_cols:
            await conn.execute("ALTER TABLE ledger_checks ADD COLUMN complete INTEGER NOT NULL DEFAULT 1")
        if "exchange_scope" not in check_cols:
            await conn.execute("ALTER TABLE ledger_checks ADD COLUMN exchange_scope TEXT NOT NULL DEFAULT ''")
        if "raw_sha256" not in check_cols:
            await conn.execute("ALTER TABLE ledger_checks ADD COLUMN raw_sha256 TEXT NOT NULL DEFAULT ''")


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS order_events(
 id INTEGER PRIMARY KEY, intent_id TEXT NOT NULL, kind TEXT NOT NULL,
 order_no TEXT, parent_no TEXT, qty REAL, price REAL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS event_intent ON order_events(intent_id,id);
CREATE TRIGGER IF NOT EXISTS ledger_requested AFTER INSERT ON order_intents
BEGIN
 INSERT INTO order_events(intent_id,kind,qty,price,created_at)
 VALUES(NEW.intent_id,'REQUESTED',NEW.qty,NEW.price,NEW.created_at);
END;
CREATE TRIGGER IF NOT EXISTS ledger_transition AFTER UPDATE ON order_intents
WHEN OLD.status<>NEW.status OR OLD.kis_order_no IS NOT NEW.kis_order_no OR OLD.price IS NOT NEW.price
BEGIN
 INSERT INTO order_events(intent_id,kind,order_no,parent_no,qty,price,created_at)
 VALUES(NEW.intent_id,NEW.status,NEW.kis_order_no,OLD.kis_order_no,NEW.qty,NEW.price,NEW.updated_at);
END;
CREATE TABLE IF NOT EXISTS ledger_dispatches(
 intent_id TEXT PRIMARY KEY REFERENCES order_intents(intent_id), sent_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS intents_by_time ON order_intents(created_at);
CREATE TABLE IF NOT EXISTS broker_orders(
 market TEXT NOT NULL, trading_day TEXT NOT NULL, order_no TEXT NOT NULL,
 parent_no TEXT, intent_id TEXT, symbol TEXT NOT NULL, side TEXT NOT NULL,
 ordered INTEGER NOT NULL, executed INTEGER NOT NULL, amount TEXT NOT NULL,
 status TEXT NOT NULL, observed REAL NOT NULL,
 {ORDER_SOURCE_COLUMN},
 PRIMARY KEY(market,trading_day,order_no)
);
CREATE TABLE IF NOT EXISTS broker_order_meta(
 market TEXT NOT NULL, trading_day TEXT NOT NULL, order_no TEXT NOT NULL,
 exchange_code TEXT NOT NULL DEFAULT '',
 attribution TEXT NOT NULL DEFAULT 'UNCLASSIFIED',
 updated_at REAL NOT NULL,
 PRIMARY KEY(market,trading_day,order_no)
);
CREATE INDEX IF NOT EXISTS broker_by_intent ON broker_orders(intent_id);
CREATE TABLE IF NOT EXISTS broker_executions(
 market TEXT, trading_day TEXT, order_no TEXT, execution_no TEXT,
 qty INTEGER NOT NULL, amount TEXT NOT NULL,
 PRIMARY KEY(market,trading_day,order_no,execution_no)
);
CREATE TABLE IF NOT EXISTS reconciliation_log(
 id INTEGER PRIMARY KEY, observed REAL NOT NULL, market TEXT NOT NULL,
 symbol TEXT NOT NULL, intent_id TEXT, kind TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_holds(
 market TEXT NOT NULL, symbol TEXT NOT NULL, reason TEXT NOT NULL,
 detail TEXT NOT NULL, since REAL NOT NULL,
 PRIMARY KEY(market,symbol,reason)
);
CREATE TABLE IF NOT EXISTS position_snapshots(
 id INTEGER PRIMARY KEY, market TEXT, symbol TEXT, observed REAL,
 qty REAL, broker_net REAL, expected REAL
);
CREATE INDEX IF NOT EXISTS snapshots_by_symbol ON position_snapshots(market,symbol,id);
CREATE TABLE IF NOT EXISTS manual_trade_info(
 market TEXT, trading_day TEXT, order_no TEXT, basis REAL, trade_time TEXT,
 PRIMARY KEY(market,trading_day,order_no)
);
CREATE TABLE IF NOT EXISTS ledger_failures(
 observed REAL NOT NULL, kind TEXT NOT NULL, incomplete INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_failures_time ON ledger_failures(observed);
CREATE INDEX IF NOT EXISTS broker_parent ON broker_orders(market,trading_day,parent_no);
CREATE TABLE IF NOT EXISTS ledger_checks(
 market TEXT, trading_day TEXT, stage TEXT, checked_at REAL, row_count INTEGER,
 pages INTEGER NOT NULL DEFAULT 1, complete INTEGER NOT NULL DEFAULT 1,
 exchange_scope TEXT NOT NULL DEFAULT '', raw_sha256 TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(market,trading_day,stage)
);
CREATE TABLE IF NOT EXISTS broker_raw_pages(
 id INTEGER PRIMARY KEY,
 market TEXT NOT NULL,
 trading_day TEXT NOT NULL,
 endpoint TEXT NOT NULL,
 exchange_scope TEXT NOT NULL DEFAULT '',
 page_count INTEGER NOT NULL DEFAULT 1,
 complete INTEGER NOT NULL DEFAULT 1,
 fetched_at REAL NOT NULL,
 payload_sha256 TEXT NOT NULL,
 raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS raw_pages_day ON broker_raw_pages(market,trading_day,endpoint,id);
CREATE TABLE IF NOT EXISTS broker_order_adjustments(
 id INTEGER PRIMARY KEY,
 observed REAL NOT NULL,
 market TEXT NOT NULL,
 trading_day TEXT NOT NULL,
 order_no TEXT NOT NULL,
 symbol TEXT NOT NULL,
 kind TEXT NOT NULL,
 prev_executed INTEGER,
 new_executed INTEGER,
 prev_amount TEXT,
 new_amount TEXT,
 detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS broker_adj_day ON broker_order_adjustments(market,trading_day,order_no);
CREATE TABLE IF NOT EXISTS intent_attribution_overrides(
 intent_id TEXT PRIMARY KEY,
 attribution TEXT NOT NULL,
 reason TEXT,
 updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_baseline_statements(
 market TEXT NOT NULL,
 statement_date TEXT NOT NULL,
 symbol TEXT NOT NULL,
 qty REAL NOT NULL,
 cash_balance REAL NOT NULL DEFAULT 0,
 currency TEXT NOT NULL DEFAULT 'KRW',
 source TEXT NOT NULL DEFAULT 'broker_statement',
 verified_at REAL NOT NULL,
 note TEXT,
 PRIMARY KEY(market,statement_date,symbol)
);
CREATE TABLE IF NOT EXISTS ledger_period_status(
 market TEXT NOT NULL,
 trading_day TEXT NOT NULL,
 status TEXT NOT NULL,
 broker_missing_cnt INTEGER NOT NULL DEFAULT 0,
 internal_missing_cnt INTEGER NOT NULL DEFAULT 0,
 qty_diff_cnt INTEGER NOT NULL DEFAULT 0,
 unexplained_amount TEXT NOT NULL DEFAULT '0',
 unclassified_cnt INTEGER NOT NULL DEFAULT 0,
 replay_idempotent INTEGER NOT NULL DEFAULT 0,
 baseline_verified INTEGER NOT NULL DEFAULT 0,
 balance_ok INTEGER NOT NULL DEFAULT 0,
 detail_json TEXT,
 evaluated_at REAL NOT NULL,
 PRIMARY KEY(market,trading_day)
);
CREATE TABLE IF NOT EXISTS ledger_amounts(
 fill_id INTEGER PRIMARY KEY REFERENCES fills(fill_id), amount TEXT NOT NULL, recorded_at REAL NOT NULL
);
CREATE VIEW IF NOT EXISTS priced_fills AS
 SELECT f.fill_id,f.intent_id,f.qty,f.filled_at,f.source,
        COALESCE(CAST(a.amount AS REAL)/NULLIF(f.qty,0),f.price) AS price
 FROM fills f LEFT JOIN ledger_amounts a USING(fill_id);
CREATE VIEW IF NOT EXISTS broker_order_actions AS
 SELECT b.*, CASE
 WHEN b.intent_id IS NULL THEN '계좌주 수동 매매'
 WHEN COALESCE(b.parent_no,'')='' THEN '에이전트 주문'
 WHEN EXISTS(SELECT 1 FROM order_events e WHERE e.intent_id=b.intent_id
      AND ltrim(e.order_no,'0')=b.order_no) THEN '에이전트 정정·취소'
 ELSE '정정·취소 주체 미확인' END AS action_source
 FROM broker_orders b;
"""
