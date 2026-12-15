"""Saved filters and immutable SKU selections over the verified file head."""
import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..operations.file_pipeline import _digest, _json, _root, _write_json
from .contracts import ExtractionQuery
from .file_current import extract_file_current


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class FileLists:
    def __init__(self, cfg, kind):
        self.cfg, self.kind = cfg, kind
        self.key = kind + "_id"
        self.root = _root(cfg) / (kind + "s")
        if self.root.resolve() != self.root:
            raise ValueError("FILE_LIST_ALIAS")

    def _path(self, key):
        import re
        if not re.fullmatch(("view" if self.kind == "view" else "sel") + "_[a-f0-9]{12}", key):
            raise ValueError("INVALID_LIST_ID")
        path = self.root / (key + ".json")
        if path.resolve() != path:
            raise ValueError("FILE_LIST_ALIAS")
        return path

    def _save(self, row):
        self.root.mkdir(exist_ok=True)
        _write_json(self._path(row[self.key]), {"row": row, "sha256": _hash(row)})
        return row

    def get(self, key):
        path = self._path(key)
        if not path.exists():
            return None
        doc = _json(path)
        row = doc["row"]
        if row[self.key] != key or _hash(row) != doc["sha256"] or ExtractionQuery.from_dict(row["query"]).query_hash() != row["query_hash"]:
            raise ValueError("FILE_LIST_EVIDENCE_CHANGED")
        return row

    def list(self):
        rows = [self.get(p.stem) for p in self.root.glob("*.json")]
        if self.kind == "view":
            return sorted(rows, key=lambda r: (r["name"], r["view_id"]))
        for row in rows:
            row.pop("members")
        return sorted(rows, key=lambda r: r["created_at"], reverse=True)

    def create(self, name, query, description="", *, view_id=None):
        q = ExtractionQuery.from_dict(query)
        now = datetime.now(timezone.utc).isoformat()
        row = dict(name=name, description=description, created_at=now)
        if self.kind == "view":
            row.update(view_id="view_" + uuid.uuid4().hex[:12], is_system=False, updated_at=now)
        else:
            if view_id and not FileLists(self.cfg, "view").get(view_id):
                raise ValueError("VIEW_NOT_FOUND")
            q = ExtractionQuery.from_dict({**q.normalized(), "limit": 10000, "offset": 0})
            result = extract_file_current(self.cfg, q)
            members = [r["official_sku"] for r in result.items]
            while len(members) < result.matched_count:
                page = extract_file_current(self.cfg, ExtractionQuery.from_dict({**q.normalized(), "offset": len(members)}))
                if not page.items or page.source_commit_id != result.source_commit_id:
                    raise ValueError("SELECTION_SOURCE_CHANGED")
                members.extend(r["official_sku"] for r in page.items)
            if len(set(members)) != result.matched_count:
                raise ValueError("SELECTION_MEMBERS_INVALID")
            row.update(selection_id="sel_" + uuid.uuid4().hex[:12], created_from_view_id=view_id,
                       source_commit_id=result.source_commit_id, matched_count=len(members), members=members)
        row.update(query=q.normalized(), query_hash=q.query_hash())
        if self._path(row[self.key]).exists():
            raise ValueError("LIST_ALREADY_EXISTS")
        return self._save(row)

    def update(self, key, *, name=None, description=None, query=None):
        row = self.get(key)
        if self.kind != "view" or not row or row["is_system"]:
            raise ValueError("VIEW_NOT_EDITABLE")
        q = ExtractionQuery.from_dict(query if query is not None else row["query"])
        row.update(name=name or row["name"], description=row["description"] if description is None else description,
                   query=q.normalized(), query_hash=q.query_hash(), updated_at=datetime.now(timezone.utc).isoformat())
        return self._save(row)

    def delete(self, key):
        if self.kind != "view" or (self.get(key) or {}).get("is_system", True):
            raise ValueError("VIEW_NOT_EDITABLE")
        self._path(key).rename(self.root / (key + ".retired"))


class FileArtifacts:
    def __init__(self, cfg):
        self.cfg = cfg

    def record(self, **metadata):
        path = _root(self.cfg) / "artifacts"
        if path.resolve() != path:
            raise ValueError("ARTIFACT_ALIAS")
        path.mkdir(exist_ok=True)
        row = {k: str(v) if isinstance(v, Path) else v for k, v in metadata.items()}
        row.update(created_at=datetime.now(timezone.utc).isoformat(), file_hash=_digest(metadata["file_path"]))
        _write_json(path / (uuid.uuid4().hex + ".json"), row)
        return row

    def export(self, key, kind, target):
        from ..delivery.artifacts import ArtifactService
        from ..images.service import _resolve
        from ..exporting.service import _resolve_image_eligibility
        directory = Path(self.cfg["paths"]["exports"]).resolve() / "preview"
        path = Path(target).resolve()
        if (not path.is_relative_to(directory) or path.suffix.lower() != "." + kind
                or path.exists() or Path(str(path) + ".manifest.json").exists()):
            raise ValueError("NEW_PREVIEW_PATH_REQUIRED")
        selection = FileLists(self.cfg, "selection").get(key)
        if not selection or not selection["members"]:
            raise ValueError("EMPTY_OR_UNKNOWN_SELECTION")
        members = selection["members"]
        result = extract_file_current(self.cfg, ExtractionQuery(skus=tuple(members), limit=10000))
        if result.matched_count != len(result.items):
            raise ValueError("SELECTION_PAGE_INCOMPLETE")
        source = (selection["source_commit_id"],)
        current = (result.source_commit_id,)
        if kind == "csv":
            return ArtifactService._csv(self, key, path, members, source, current, result.items)
        folder = _resolve(self.cfg, self.cfg["images"].get("derivative_root"),
                          self.cfg["paths"]["images"] / "derivatives") / "excel_250"
        eligibility = _resolve_image_eligibility(self.cfg, ({**r, "sku": r["official_sku"]} for r in result.items), folder)
        valid = {sku for sku, ok in eligibility.items() if ok}
        return ArtifactService._zip(self, key, folder, path, members, source, current, valid)
