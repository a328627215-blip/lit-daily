#!/usr/bin/env python3
"""Thread-safe per-domain rate limiter and persistent DOI enrichment cache.

Used by daily_literature_digest.py to:
1. Run Crossref / Elsevier / Unpaywall enrichment concurrently across domains
   while strictly honoring polite per-domain intervals.
2. Cache resolved DOI abstracts, affiliations, and OA status on disk so
   repeated runs (e.g. `--include-seen` or augment merges) skip redundant calls.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any


class DomainRateLimiter:
    """Thread-safe per-domain minimum-interval rate limiter."""

    def __init__(self, default_interval: float = 0.25) -> None:
        self._default = max(0.0, float(default_interval))
        self._lock = threading.Lock()
        self._domain_locks: dict[str, threading.Lock] = {}
        self._last_ts: dict[str, float] = {}

    def _lock_for(self, domain: str) -> threading.Lock:
        with self._lock:
            lk = self._domain_locks.get(domain)
            if lk is None:
                lk = threading.Lock()
                self._domain_locks[domain] = lk
            return lk

    def wait(self, url_or_domain: str, interval: float | None = None) -> None:
        gap = self._default if interval is None else max(0.0, float(interval))
        if gap <= 0:
            return
        if "://" in url_or_domain:
            domain = urllib.parse.urlparse(url_or_domain).netloc.lower() or url_or_domain.lower()
        else:
            domain = url_or_domain.lower()
        lk = self._lock_for(domain)
        with lk:
            now = time.monotonic()
            prev = self._last_ts.get(domain)
            if prev is not None:
                remain = gap - (now - prev)
                if remain > 0:
                    time.sleep(remain)
            self._last_ts[domain] = time.monotonic()


class DoiEnrichmentCache:
    """Thread-safe JSON cache for DOI abstracts, affiliations, and OA state."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        hit_ttl_days: int = 30,
        miss_ttl_days: int = 3,
        max_entries: int = 8000,
    ) -> None:
        self.path = path
        self.hit_ttl_days = hit_ttl_days
        self.miss_ttl_days = miss_ttl_days
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0
        if path and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = raw
            except (OSError, json.JSONDecodeError):
                self._data = {}

    @staticmethod
    def _norm(doi: str) -> str:
        return str(doi or "").strip().lower()

    def _is_fresh(self, entry: dict[str, Any], is_hit: bool) -> bool:
        ts = entry.get("cached_at")
        if not ts:
            return False
        try:
            then = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if then.tzinfo is None:
                then = then.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return False
        age_days = (dt.datetime.now(dt.timezone.utc) - then).total_seconds() / 86400.0
        ttl = self.hit_ttl_days if is_hit else self.miss_ttl_days
        return age_days <= ttl

    def apply_abstract(self, paper: dict[str, Any]) -> bool:
        """Apply cached abstract/affiliations onto paper. Returns True on cache hit."""
        key = self._norm(paper.get("doi", ""))
        if not key:
            return False
        with self._lock:
            entry = self._data.get(key)
            if not entry or "abstract_checked" not in entry:
                self.misses += 1
                return False
            has_abs = bool(entry.get("abstract_en"))
            if not self._is_fresh(entry, is_hit=has_abs):
                self.misses += 1
                return False
            self.hits += 1
            entry_copy = dict(entry)

        if entry_copy.get("abstract_en") and not paper.get("abstract_en"):
            paper["abstract_en"] = entry_copy["abstract_en"]
            paper["abstract"] = entry_copy["abstract_en"]
            paper["abstract_status"] = "found"
            if entry_copy.get("abstract_source"):
                paper["abstract_source"] = entry_copy["abstract_source"]
        if entry_copy.get("affiliations") and not paper.get("first_author_affiliation"):
            paper["affiliations"] = list(entry_copy["affiliations"])
            paper["first_author_affiliation"] = entry_copy["affiliations"][0]
        return True

    def store_abstract(self, paper: dict[str, Any]) -> None:
        key = self._norm(paper.get("doi", ""))
        if not key:
            return
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._lock:
            cur = dict(self._data.get(key) or {})
            cur["abstract_checked"] = True
            cur["cached_at"] = now_iso
            if paper.get("abstract_en"):
                cur["abstract_en"] = paper["abstract_en"]
                if paper.get("abstract_source"):
                    cur["abstract_source"] = paper["abstract_source"]
            if paper.get("affiliations"):
                cur["affiliations"] = list(paper["affiliations"]) if isinstance(paper["affiliations"], list) else [paper["affiliations"]]
            self._data[key] = cur

    def apply_oa(self, paper: dict[str, Any]) -> bool:
        """Apply cached OA/PDF status onto paper. Returns True on cache hit."""
        key = self._norm(paper.get("doi", ""))
        if not key:
            return False
        with self._lock:
            entry = self._data.get(key)
            if not entry or "oa_checked" not in entry:
                self.misses += 1
                return False
            resolved = entry.get("pdf_access") not in ("", "unknown", None)
            if not self._is_fresh(entry, is_hit=resolved):
                self.misses += 1
                return False
            self.hits += 1
            entry_copy = dict(entry)

        for field in ("pdf_access", "oa_status", "pdf_url", "oa_landing_url", "publisher_pdf_url"):
            if field in entry_copy:
                paper[field] = entry_copy[field]
        return True

    def store_oa(self, paper: dict[str, Any]) -> None:
        key = self._norm(paper.get("doi", ""))
        if not key:
            return
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._lock:
            cur = dict(self._data.get(key) or {})
            cur["oa_checked"] = True
            cur["cached_at"] = now_iso
            for field in ("pdf_access", "oa_status", "pdf_url", "oa_landing_url", "publisher_pdf_url"):
                if field in paper:
                    cur[field] = paper[field]
            self._data[key] = cur

    def save(self) -> None:
        if not self.path:
            return
        with self._lock:
            if len(self._data) > self.max_entries:
                ordered = sorted(
                    self._data.items(),
                    key=lambda kv: str(kv[1].get("cached_at") or ""),
                    reverse=True,
                )
                self._data = dict(ordered[: self.max_entries])
            payload = dict(self._data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
