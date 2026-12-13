"""Read the sealed CURRENT product catalogue without a database."""
from datetime import datetime, timedelta, timezone

from ..exporting.profiles import load_profile
from ..exporting.service import resolve_formal_source
from ..operations.file_pipeline import read_current
from .contracts import ExtractionQuery, ExtractionResult

_UNSUPPORTED = (
    "price_change", "min_change_amount", "min_change_percent", "event_types", "event_from", "event_to",
    "event_last_n_days", "has_image", "image_ready_for_export", "image_statuses", "localization_status",
)
_MISSING = {
    "category": ("cat1_zh", "cat1_es"), "spec": ("spec_zh", "spec_es"),
    "description": ("desc_zh", "desc_es"), "localization": ("name_zh",),
    **{key: (key,) for key in ("name_zh", "cat1_zh", "cat2_zh", "spec_zh", "desc_zh", "details_zh")},
}
_SORTS = {"sku": ("sku",), "name": ("name_zh", "name_es"), "current_price": ("current_price",),
          "first_seen": ("first_seen",), "last_seen": ("last_seen",)}
_LOCALIZED_KEYS = dict(name="name", cat1="cat1", cat2="cat2", spec="spec", description="desc", details="details")


def extract_file_current(cfg: dict, query: ExtractionQuery) -> ExtractionResult:
    q = query
    if not 1 <= q.limit <= 10000 or q.offset < 0:
        raise ValueError("PAGINATION_INVALID")
    if q.sort not in _SORTS:
        raise ValueError(f"FILE_EXTRACTION_SORT_UNSUPPORTED:{q.sort}")
    unsupported = [key for key in _UNSUPPORTED if getattr(q, key) not in (None, "", ())]
    if any(str(status).upper() != "CURRENT" for status in q.statuses):
        unsupported.append("statuses")
    missing_fields = [str(key).lower() for key in q.missing_fields]
    unsupported.extend(f"missing_fields.{key}" for key in missing_fields if key not in _MISSING)
    if unsupported:
        raise ValueError("FILE_EXTRACTION_EVIDENCE_UNAVAILABLE:" + ",".join(unsupported))

    _, _, commit = read_current(cfg)
    source = resolve_formal_source(cfg, export_date=commit["date"], requested_run_id=commit["run_id"],
                                   profile=load_profile(cfg, language="es", no_images=True))
    categorical = ((q.canonical_ids or ((q.canonical_id,) if q.canonical_id else ()), ("canonical_id",)),
                   (q.skus, ("sku",)), (q.cat1, ("cat1_zh", "cat1_es")), (q.cat2, ("cat2_zh", "cat2_es")))
    flags = ((q.promotion, "promotion"), (q.new_badge, "is_new_badge"), (q.sustainable, "sustainable"))
    now = datetime.now(timezone.utc)
    limits = (
        ("current_price", q.min_price, q.max_price), ("price_min", q.historical_low_min, q.historical_low_max),
        ("price_max", q.historical_high_min, q.historical_high_max),
        ("first_seen", q.first_seen_from, q.first_seen_to), ("last_seen", q.last_seen_from or q.date_from, q.last_seen_to or q.date_to),
        ("last_seen", (now - timedelta(days=q.last_n_days)).date().isoformat() if q.last_n_days is not None else None, None),
    )
    term = " ".join((q.keyword or "").lower().split())
    rows = []
    for row in source.records:
        if term and not any(term in str(row.get(key) or "").lower() for key in ("sku", "name_zh", "name_es")):
            continue
        if any(values and _first(row, keys) not in values for values, keys in categorical):
            continue
        if any(value is not None and row.get(key) is not value for value, key in flags):
            continue
        if any(not _within(row.get(key), low, high) for key, low, high in limits):
            continue
        if q.has_original_price is not None and _has_original_price(row) is not q.has_original_price:
            continue
        if not all(_first(row, _MISSING[key]) is None for key in missing_fields):
            continue
        rows.append(row)
    rows.sort(key=lambda row: row["sku"])
    rows.sort(key=lambda row: (_first(row, _SORTS[q.sort]) is not None, _first(row, _SORTS[q.sort])),
              reverse=q.descending)
    items = tuple(_extract_row(row) for row in rows[q.offset:q.offset + q.limit])
    return ExtractionResult(q.normalized(), q.query_hash(), len(rows), items,
                            {"field": q.sort, "descending": q.descending, "secondary": "sku"},
                            {"limit": q.limit, "offset": q.offset, "returned": len(items),
                             "has_more": q.offset + len(items) < len(rows)}, source.source_commit_id, now.isoformat())


def _first(row: dict, keys: tuple):
    return next((row[key] for key in keys if row.get(key) is not None and str(row[key]).strip()), None)


def _within(value, low, high) -> bool:
    return (low is None or (value is not None and value >= low)) and (high is None or (value is not None and value <= high))


def _has_original_price(row: dict) -> bool:
    original, price = row.get("original_price"), row.get("current_price")
    return original is not None and price is not None and original > price


def _extract_row(row: dict) -> dict:
    result = {key: row.get(key) for key in ("canonical_id", "name_es", "current_price", "original_price",
                                           "status", "product_url", "image_url")}
    fields = {"official_sku": "sku", "first_seen_at": "first_seen", "last_seen_at": "last_seen",
              "last_confirmed_at": "last_seen", "action_new_badge": "is_new_badge", "promotion_active": "promotion",
              "sustainable_badge": "sustainable", "historical_low": "price_min", "historical_high": "price_max"}
    result.update({key: row.get(source) for key, source in fields.items()})
    for language in ("es", "zh"):
        result.update({f"{language}_{key}": row.get(f"{source}_{language}") for key, source in _LOCALIZED_KEYS.items()})
    return result
