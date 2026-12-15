PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, business_day TEXT NOT NULL, finished_at TEXT NOT NULL,
    complete INTEGER NOT NULL CHECK(complete IN (0,1)), sku_count INTEGER NOT NULL,
    evidence TEXT NOT NULL, warnings TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS products (
    official_sku TEXT PRIMARY KEY CHECK(length(official_sku)>0 AND official_sku NOT GLOB '*[^0-9]*'),
    name_es TEXT, cat1_es TEXT, cat2_es TEXT, spec_es TEXT, desc_es TEXT, details_es TEXT,
    product_url TEXT, image_url TEXT, image_path TEXT, unit_price TEXT,
    current_cents INTEGER CHECK(current_cents>0), original_cents INTEGER, discount REAL,
    promotion INTEGER, is_new_badge INTEGER, sustainable INTEGER, raw_tags TEXT,
    source_hashes TEXT NOT NULL CHECK(json_valid(source_hashes)),
    export_fields TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(export_fields)), image_sha256 TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS sku_state (
    official_sku TEXT PRIMARY KEY REFERENCES products,
    status TEXT NOT NULL CHECK(status IN ('ACTIVE','MISSING','OFFLINE','HISTORICAL','UNKNOWN')),
    first_seen TEXT, last_seen TEXT, missing_count INTEGER CHECK(missing_count>=0),
    last_missing TEXT, offline_date TEXT, counted_day TEXT, last_seen_run TEXT REFERENCES runs
) STRICT;
CREATE TABLE IF NOT EXISTS translations (
    official_sku TEXT REFERENCES products, field TEXT CHECK(field IN ('name','cat1','cat2','spec','description','details')),
    source_hash TEXT NOT NULL, zh TEXT, status TEXT NOT NULL CHECK(status IN ('PENDING','STALE','APPROVED','REVIEW')),
    approved_by TEXT, approved_at TEXT, reason TEXT,
    CHECK(status!='APPROVED' OR (length(trim(coalesce(zh,'')))>0 AND length(trim(coalesce(approved_by,'')))>0
          AND approved_at IS NOT NULL AND datetime(approved_at) IS NOT NULL)),
    PRIMARY KEY (official_sku,field,source_hash)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS price_events (
    official_sku TEXT REFERENCES products, day TEXT, ordinal INTEGER,
    kind TEXT NOT NULL, old_cents INTEGER, new_cents INTEGER NOT NULL CHECK(new_cents>0), original_cents INTEGER,
    PRIMARY KEY(official_sku,day,ordinal)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
    official_sku TEXT REFERENCES products, day TEXT, ordinal INTEGER,
    kind TEXT NOT NULL, old_value TEXT, new_value TEXT, note TEXT,
    PRIMARY KEY(official_sku,day,ordinal)
) STRICT, WITHOUT ROWID;

CREATE UNIQUE INDEX IF NOT EXISTS one_daily ON runs(business_day) WHERE complete=1;
CREATE VIEW IF NOT EXISTS current_es AS
    SELECT p.* FROM products p JOIN sku_state s USING(official_sku)
    WHERE s.last_seen_run=(SELECT run_id FROM runs WHERE complete=1 ORDER BY finished_at DESC,run_id DESC LIMIT 1);
CREATE VIEW IF NOT EXISTS current_zh AS
    SELECT p.official_sku, max(zh) FILTER(WHERE field='name') name_zh,
        max(zh) FILTER(WHERE field='cat1') cat1_zh, max(zh) FILTER(WHERE field='cat2') cat2_zh,
        max(zh) FILTER(WHERE field='spec') spec_zh, max(zh) FILTER(WHERE field='description') desc_zh,
        max(zh) FILTER(WHERE field='details') details_zh
    FROM current_es p LEFT JOIN translations t ON t.official_sku=p.official_sku AND t.status='APPROVED'
        AND t.source_hash=json_extract(p.source_hashes,'$.' || t.field)
    GROUP BY p.official_sku;
CREATE UNIQUE INDEX IF NOT EXISTS one_approval ON translations(official_sku,field) WHERE status='APPROVED';
