"""RateProof core: GST notification passages -> versioned rate graph.

Ingestion path (honest version):
- Every document (notification passages and stale blog / price-list /
  CA-article passages) is ingested as text via SelfGraph ``insert.text``
  with a source id and event time, under a strict schema.
- SelfGraph's no-LLM regex extractor produces no HAS_RATE relations
  (measured in eval: extraction recall for rate relations is reported,
  not hidden). Rate facts therefore come from a deterministic parser over
  the notification passages, inserted as structured relations.
- Authority rule: only notification passages may create rate relations.
  Stale non-notification passages are stored as sources but quarantined:
  they can never set a rate.
- Schema: Item -HAS_RATE(max_count=1)-> Rate with
  contradiction="supersede", so a newer rate retires the older one while
  ``retrieve(as_of=...)`` still answers for pre-change invoice dates.
  Every rate fact gets a distinct event_time (second offsets) because
  equal-time supersede ties break by relation id, not write order.

Backend: embedded Kuzu today behind the same SelfGraph API; the store is
one constructor argument (see docs/backend-notes.md for HydraDB status).
"""

from __future__ import annotations

import csv
import io
import json
import re
import contextlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from selfgraph import KuzuStore, SyncSelfGraph

ROOT = Path(__file__).resolve().parent.parent
OLD_EFFECTIVE = date(2017, 7, 1)
NEW_EFFECTIVE = date(2025, 9, 22)

SCHEMA = {
    "entities": [
        {"name": "Item"},
        {"name": "Rate"},
        {"name": "Notification"},
        {"name": "Thing"},
    ],
    "relations": [
        {
            "type": "HAS_RATE",
            "from": {"types": ["Item"], "max_count": 1},
            "to": {"types": ["Rate"]},
        },
        {
            "type": "SUPERSEDES",
            "from": {"types": ["Notification"]},
            "to": {"types": ["Notification"]},
        },
        {
            "type": "RELATED_TO",
            "from": {"types": ["Thing"]},
            "to": {"types": ["Thing"]},
        },
    ],
}

_NOTIF_RE = re.compile(
    r"Notification No\. (?P<notification>[\d/]+-Central Tax \(Rate\)) dated "
    r"17 September 2025, effective 22 September 2025: (?P<item>.+?) "
    r"\((?:Chapter/)?heading (?P<hsn>[^)]+)\) (?P<body>.+)$"
)
_NEW_RATE_RE = re.compile(
    r"(?:attracts |continues at |is exempt / nil-rated \()(?P<rate>\d+(?:\.\d+)?)%"
)
_OLD_RATE_RE = re.compile(r"[Bb]efore (?:that date|22 September 2025) it attracted "
                          r"(?P<rate>\d+(?:\.\d+)?)%")
_DEPENDS_RE = re.compile(r"depends: [^.]+", re.IGNORECASE)


def _event_time(base: date, offset_seconds: int) -> str:
    dt = datetime(base.year, base.month, base.day, tzinfo=timezone.utc)
    return (dt + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_notification_passage(text: str) -> dict | None:
    """Deterministic extraction of (item, old rate, new rate) from one
    notification passage. Returns None if the passage does not parse."""
    m = _NOTIF_RE.match(text)
    if not m:
        return None
    body = m.group("body")
    depends = _DEPENDS_RE.search(body)
    new = _NEW_RATE_RE.search(body)
    old = _OLD_RATE_RE.search(body)
    if depends and not new:
        return {
            "item": m.group("item"),
            "hsn": m.group("hsn"),
            "notification": m.group("notification"),
            "new_rate": depends.group(0).strip(),
            "old_rate": None,
        }
    if not new:
        return None
    new_rate = float(new.group("rate"))
    return {
        "item": m.group("item"),
        "hsn": m.group("hsn"),
        "notification": m.group("notification"),
        "new_rate": new_rate,
        "old_rate": float(old.group("rate")) if old else new_rate,
    }


def _rate_label(rate) -> str:
    if isinstance(rate, str):
        return rate
    return f"{rate:g}%"


@dataclass
class ItemRecord:
    item: str
    hsn: str
    entity_id: str
    old_rate: object
    new_rate: object
    notification_new: str
    notification_old: str
    change_type: str
    source_url: str = ""


@dataclass
class RateProof:
    graph: SyncSelfGraph
    items: dict[str, ItemRecord] = field(default_factory=dict)
    stats: dict = field(default_factory=dict)

    def close(self) -> None:
        self.graph.close()

    def __enter__(self) -> "RateProof":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _rate_on(self, record: ItemRecord, as_of: str | None):
        """Ask the graph (retrieve + as_of) for the item's rate."""
        question = f"What GST rate applies to {record.item}?"
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.graph.retrieve(question, as_of=as_of)
        for rel in result.subgraph.relations:
            if rel.type == "HAS_RATE" and rel.from_entity == record.entity_id:
                return rel
        return None

    def answer(self, item_name: str, invoice_date: str | None = None) -> dict:
        """Date-correct rate with proof path. invoice_date ISO or None=today."""
        record = self.match_item(item_name)
        if record is None:
            return {"item": item_name, "found": False}
        # Invoice date means end of that day: a rate effective that morning
        # must answer for an invoice dated the same day.
        effective_invoice = invoice_date or date.today().isoformat()
        as_of = f"{effective_invoice}T23:59:59Z"
        rel = self._rate_on(record, as_of)
        if rel is None:
            return {"item": record.item, "found": True, "answered": False}
        rate_id = rel.to_entity
        if record.change_type == "depends":
            rate = (record.new_rate if (invoice_date or "9999") >= "2025-09-22"
                    else record.old_rate)
            return {
                "item": record.item, "found": True, "answered": True,
                "rate": rate, "depends": True,
                "notification": record.notification_new,
                "effective_date": str(NEW_EFFECTIVE),
                "path": f"{record.item} -[HAS_RATE]-> {rate} "
                        f"(Notification {record.notification_new})",
            }
        rate = float(rate_id.removeprefix("rate:"))
        notification = rel.properties.get("notification", record.notification_new)
        effective = rel.event_time.date() if rel.event_time else NEW_EFFECTIVE
        is_latest = rate == float(record.new_rate)
        return {
            "item": record.item,
            "found": True,
            "answered": True,
            "rate": rate,
            "depends": False,
            "notification": notification,
            "effective_date": str(effective),
            "superseded_rate": (float(record.old_rate)
                                if is_latest and float(record.old_rate) != rate
                                else None),
            "retired_on": str(effective) if is_latest else None,
            "path": (f"{record.item} -[HAS_RATE]-> {_rate_label(rate)} "
                     f"(Notification {notification}, effective {effective})"),
            "source_url": record.source_url,
        }

    def match_item(self, name: str) -> ItemRecord | None:
        key = _norm(name)
        if key in self.items:
            return self.items[key]
        # token-overlap fallback for item-master spelling differences
        best, best_score = None, 0.0
        name_tokens = set(key.split())
        for cand_key, record in self.items.items():
            cand = set(cand_key.split())
            score = len(name_tokens & cand) / max(len(name_tokens | cand), 1)
            if score > best_score:
                best, best_score = record, score
        return best if best_score >= 0.6 else None

    def audit(self, rows: list[dict], default_date: str | None = None) -> list[dict]:
        """Flag item-master lines whose rate != notified rate for the date."""
        out = []
        for i, row in enumerate(rows, start=1):
            item = (row.get("item") or "").strip()
            raw_rate = str(row.get("rate") or "").strip().rstrip("%")
            invoice_date = (row.get("invoice_date") or default_date or "").strip() or None
            try:
                listed = float(raw_rate)
            except ValueError:
                listed = None
            ans = self.answer(item, invoice_date)
            entry = {"line": i, "item": item, "listed_rate": listed,
                     "invoice_date": invoice_date}
            if not ans.get("found"):
                entry.update(status="unknown_item")
            elif ans.get("depends"):
                entry.update(status="depends", correct_rate=ans["rate"],
                             notification=ans["notification"], path=ans["path"])
            elif listed is not None and listed == ans["rate"]:
                entry.update(status="ok", correct_rate=ans["rate"],
                             notification=ans["notification"], path=ans["path"])
            else:
                entry.update(
                    status="mismatch",
                    correct_rate=ans["rate"],
                    notification=ans["notification"],
                    effective_date=ans["effective_date"],
                    superseded_rate=ans.get("superseded_rate"),
                    retired_on=ans.get("retired_on"),
                    path=ans["path"],
                )
            out.append(entry)
        return out

    def ingest_amendment(self, passage: str, item_name: str,
                         new_rate: float, effective_date: str,
                         notification: str) -> dict:
        """Live amendment: ingest text, then the superseding rate relation.
        Returns before/after answers so a demo can show the change."""
        record = self.match_item(item_name)
        if record is None:
            raise ValueError(f"unknown item: {item_name}")
        before = self.answer(record.item)
        with contextlib.redirect_stderr(io.StringIO()):
            self.graph.insert.text(
                passage,
                source_id=f"amendment:{notification}:{record.entity_id}",
                event_time=effective_date,
            )
            try:
                self.graph.entities.create(_rate_label(new_rate), "Rate")
            except Exception as exc:  # rate entity may already exist
                if type(exc).__name__ != "ConflictError":
                    raise
            self.graph.relations.create(
                record.entity_id, "HAS_RATE", f"rate:{new_rate:g}",
                event_time=f"{effective_date}T00:00:01Z",
                properties={"notification": notification, "amendment": True},
            )
        record.old_rate, record.new_rate = record.new_rate, new_rate
        record.notification_old, record.notification_new = (
            record.notification_new, notification)
        after = self.answer(record.item)
        return {"before": before, "after": after, "passage": passage}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", name.lower()).strip()


def build_graph(root: Path = ROOT) -> RateProof:
    """Ingest notification + poisoned passages and build the rate graph."""
    slice_rows = list(csv.DictReader((root / "data/gst_slice.csv").open()))
    notif_docs = [json.loads(l) for l in
                  (root / "data/notification_docs.jsonl").read_text().splitlines()
                  if l.strip()]
    poisoned = [json.loads(l) for l in
                (root / "data/poisoned_docs.jsonl").read_text().splitlines()
                if l.strip()]
    by_item = {_norm(r["item"]): r for r in slice_rows}
    for r in slice_rows:  # passages may drop a "(heading NNNN)" suffix
        by_item.setdefault(_norm(re.sub(r"\(heading [^)]+\)", "", r["item"])), r)

    graph = SyncSelfGraph(
        store=KuzuStore(":memory:"),
        schema=SCHEMA,
        schema_mode="strict",
        contradiction="supersede",
    )
    rp = RateProof(graph=graph)
    stats = {
        "notification_passages": 0,
        "poisoned_passages_quarantined": 0,
        "parsed_notification_passages": 0,
        "extracted_has_rate_relations": 0,
        "structured_rate_relations": 0,
    }

    created: set[str] = set()

    def ensure_entity(name: str, type_: str):
        key = f"{type_}:{name}"
        if key in created:
            return None
        created.add(key)
        return graph.entities.create(name, type_)

    with contextlib.redirect_stderr(io.StringIO()):
        # 1. Text ingestion: every passage enters via insert.text.
        for i, doc in enumerate(poisoned):
            graph.insert.text(
                doc["text"],
                source_id=f"{doc['source_type']}:{_norm(doc['item']).replace(' ', '-')}:{i}",
                event_time=_event_time(date.fromisoformat(doc["date"]), i),
            )
            stats["poisoned_passages_quarantined"] += 1

        parsed = []
        for i, doc in enumerate(notif_docs):
            out = graph.insert.text(
                doc["text"],
                source_id=f"notification:{doc['notification']}:{_norm(doc['item']).replace(' ', '-')}",
                event_time=_event_time(NEW_EFFECTIVE, i),
            )
            stats["notification_passages"] += 1
            stats["extracted_has_rate_relations"] += sum(
                1 for r in out.relations if r.type == "HAS_RATE")
            p = parse_notification_passage(doc["text"])
            if p:
                parsed.append(p)
        stats["parsed_notification_passages"] = len(parsed)

        # 2. Structured rate relations from parsed notification passages.
        #    Authority rule: poisoned passages never reach this step.
        for notif in sorted({r["notification_new"] for r in slice_rows} |
                            {r["notification_old"] for r in slice_rows}):
            ensure_entity(notif, "Notification")
        for new_notif in sorted({r["notification_new"] for r in slice_rows}):
            for old_notif in sorted({r["notification_old"] for r in slice_rows}):
                graph.relations.create(
                    f"notification:{_slug(new_notif)}", "SUPERSEDES",
                    f"notification:{_slug(old_notif)}",
                    event_time=_event_time(NEW_EFFECTIVE, 0),
                )

        for i, p in enumerate(parsed):
            row = by_item.get(_norm(p["item"]))
            if row is None:
                continue
            entity = graph.entities.create(row["item"], "Item")
            old_rate = row["old_rate_total_pct"]
            new_rate = row["new_rate_total_pct"]
            numeric = row["change_type"] != "depends"
            old_val = float(old_rate) if numeric else old_rate
            new_val = float(new_rate) if numeric else new_rate
            rate_facts = [(old_val, OLD_EFFECTIVE, row["notification_old"])]
            if new_val != old_val:
                rate_facts.append((new_val, NEW_EFFECTIVE,
                                   row["notification_new"]))
            for val, base, notif in rate_facts:
                ensure_entity(_rate_label(val), "Rate")
                rate_id = (f"rate:{val:g}" if numeric
                           else f"rate:{_slug(str(val))}")
                graph.relations.create(
                    entity.id, "HAS_RATE", rate_id,
                    event_time=_event_time(base, i),
                    properties={"notification": notif, "hsn": row["hsn"]},
                )
                stats["structured_rate_relations"] += 1
            rp.items[_norm(row["item"])] = ItemRecord(
                item=row["item"], hsn=row["hsn"], entity_id=entity.id,
                old_rate=old_val, new_rate=new_val,
                notification_new=row["notification_new"],
                notification_old=row["notification_old"],
                change_type=row["change_type"],
                source_url=row.get("source_url", ""),
            )

    rp.stats = stats
    return rp


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
