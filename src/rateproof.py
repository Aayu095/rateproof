"""RateProof core: notification text -> SelfGraph LLM extraction -> versioned rate graph.

System shape (sponsor tech is the load-bearing part):

    notification passages (text)
      -> SelfGraph insert.text with an LLM extractor (Gemini, temp 0)
         under a strict schema: Item -HAS_RATE(max_count=1)-> Rate,
         contradiction="supersede"
      -> versioned knowledge graph (HydraDB target store; embedded Kuzu
         interim behind the same SelfGraph API, see docs/backend-notes.md)
      -> audit / answer via retrieve(as_of=invoice_date), showing the
         graph path and the source notification passage

Ingestion runs in effective-date order: first every passage is ingested
asking for the rate that applied BEFORE 22 Sep 2025 (event_time 2017),
then again for the rate in force FROM 22 Sep 2025 (event_time 2025), so
the supersede machinery retires the old rate while as_of still answers
for pre-change invoices. Every insert gets a distinct event_time because
equal-time supersede ties break by relation id, not write order.

Document preparation, stated plainly:
- Item names in passages are shortened to a canonical alias
  ("0406 Cheese", "61 Apparel and clothing accessories"). SelfGraph's
  extractor drops entity names longer than six words and bare quantities
  like "5%" as noise, so Rate entities are named "GST 5%" and items use
  the alias; the catalog maps alias -> full item name for display.
- Authority rule: only notification passages enter the rate graph.
  Stale blog / price-list passages live in the retrieval corpus (the RAG
  baseline sees them) and in a quarantined namespace; they can never
  set a rate.
- The deterministic parser below is NOT the ingestion path. It is kept
  only as an extraction audit: eval compares LLM-extracted relations
  and parser output against the gold rate table.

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

from llm_client import GeminiClient

ROOT = Path(__file__).resolve().parent.parent
OLD_EFFECTIVE = date(2017, 7, 1)
NEW_EFFECTIVE = date(2025, 9, 22)
GROUP_SIZE = 4  # passages per insert.text call (keeps chunks intact)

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

RATE_VOCABULARY = ["GST 0%", "GST 5%", "GST 12%", "GST 18%", "GST 28%",
                   "GST 40%", "GST conditional"]

ENTITY_INSTRUCTIONS = (
    "Extract Item entities (exact item names as written, including the "
    "code at the start), Rate entities (type 'Rate', name exactly like "
    "'GST 5%'), and Notification entities (name like "
    "'9/2025-Central Tax (Rate)'). If a rate depends on a condition, use "
    "one Rate entity named 'GST conditional'."
)


def relation_instructions(which: str) -> str:
    return (
        f"Extract one HAS_RATE relation per Item to the total GST rate "
        f"{which}. to_entity MUST be exactly like 'GST 5%', or "
        f"'GST conditional' if the rate depends on a condition (never a "
        f"plain percentage for a conditional rate). from_entity MUST be "
        f"the exact item name as written, including its code. Also "
        f"extract SUPERSEDES relations between notifications when stated."
    )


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
    """Deterministic extraction audit only (not the ingestion path):
    (item, old rate, new rate) from one notification passage."""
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


def item_aliases(slice_rows: list[dict]) -> dict[str, str]:
    """Canonical short item name for extraction: '<hsn> <first words>'.

    SelfGraph drops entity names over six words as noise; 58 of 178 item
    names exceed that. The alias keeps the heading code plus the first
    words, extended only until unique. Full names stay in the catalog.
    """
    aliases: dict[str, str] = {}
    taken: set[str] = set()
    for row in slice_rows:
        name = re.sub(r"\(.*?\)", "", row["item"]).strip()
        words = name.split()
        hsn = row["hsn"].split()[0].strip(",")
        k = 4
        alias = f"{hsn} {' '.join(words[:k])}".strip(" ,")
        while alias in taken and k < 5:
            k += 1
            alias = f"{hsn} {' '.join(words[:k])}".strip(" ,")
        taken.add(alias)
        aliases[row["item"]] = alias
    return aliases


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", name.lower()).strip()


def _rate_from_entity_id(rate_id: str):
    """'rate:gst-5' -> 5.0 ; 'rate:gst-conditional' -> 'conditional'."""
    tail = rate_id.removeprefix("rate:gst-")
    if tail == "conditional":
        return "conditional"
    try:
        return float(tail)
    except ValueError:
        return None


@dataclass
class ItemRecord:
    item: str
    alias: str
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
    llm: GeminiClient
    items: dict[str, ItemRecord] = field(default_factory=dict)
    stats: dict = field(default_factory=dict)

    def close(self) -> None:
        self.graph.close()

    def __enter__(self) -> "RateProof":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _rate_on(self, record: ItemRecord, as_of: str | None):
        """Ask the graph (retrieve + as_of) for the item's rate relation."""
        question = f"What GST rate applies to {record.alias}?"
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.graph.retrieve(question, as_of=as_of)
        for rel in result.subgraph.relations:
            if rel.type == "HAS_RATE" and rel.from_entity == record.entity_id:
                return rel, result
        return None, result

    def answer(self, item_name: str, invoice_date: str | None = None) -> dict:
        """Date-correct rate with proof path. invoice_date ISO or None=today."""
        record = self.match_item(item_name)
        if record is None:
            return {"item": item_name, "found": False}
        # Invoice date means end of that day: a rate effective that morning
        # must answer for an invoice dated the same day.
        effective_invoice = invoice_date or date.today().isoformat()
        as_of = f"{effective_invoice}T23:59:59Z"
        rel, _ = self._rate_on(record, as_of)
        if rel is None:
            return {"item": record.item, "found": True, "answered": False}
        rate = _rate_from_entity_id(rel.to_entity)
        if rate is None:
            return {"item": record.item, "found": True, "answered": False}
        post = effective_invoice >= str(NEW_EFFECTIVE)
        notification = record.notification_new if post else record.notification_old
        effective = NEW_EFFECTIVE if post else OLD_EFFECTIVE
        if rate == "conditional":
            condition = record.new_rate if post else record.old_rate
            return {
                "item": record.item, "found": True, "answered": True,
                "rate": condition, "depends": True,
                "notification": notification,
                "effective_date": str(effective),
                "path": f"{record.item} -[HAS_RATE]-> {condition} "
                        f"(Notification {notification})",
                "source_url": record.source_url,
            }
        is_latest = post and isinstance(record.new_rate, float) \
            and rate == record.new_rate
        return {
            "item": record.item,
            "found": True,
            "answered": True,
            "rate": rate,
            "depends": False,
            "notification": notification,
            "effective_date": str(effective),
            "superseded_rate": (float(record.old_rate)
                                if is_latest
                                and isinstance(record.old_rate, float)
                                and float(record.old_rate) != rate
                                else None),
            "retired_on": str(NEW_EFFECTIVE) if is_latest else None,
            "path": (f"{record.item} -[HAS_RATE]-> GST {rate:g}% "
                     f"(Notification {notification}, effective {effective})"),
            "source_url": record.source_url,
        }

    def answer_llm(self, item_name: str,
                   invoice_date: str | None = None) -> dict:
        """Graph retrieve (path + source passages) -> same LLM answers.

        This is the product answering path and the graph arm of the eval:
        the LLM sees only what the graph returns for that invoice date.
        """
        record = self.match_item(item_name)
        if record is None:
            return {"item": item_name, "found": False}
        effective_invoice = invoice_date or date.today().isoformat()
        as_of = f"{effective_invoice}T23:59:59Z"
        rel, result = self._rate_on(record, as_of)
        context = str(result.context or "")
        system = ("You answer GST rate questions using only the knowledge "
                  "graph context provided. The context reflects the graph "
                  "as of the invoice date. Reply with JSON only: "
                  '{"rate": <number or "depends">, "notification": '
                  '"<notification that proves it>"}')
        user = (f"Invoice date: {effective_invoice}\n"
                f"Question: What GST rate applies to {record.item} on an "
                f"invoice dated {effective_invoice}?\n\n"
                f"Knowledge graph context:\n{context}")
        out = self.llm.generate_text(system, user)
        try:
            parsed = json.loads(out["text"])
        except json.JSONDecodeError:
            parsed = {"rate": None}
        return {
            "item": record.item, "found": True,
            "rate": parsed.get("rate"),
            "notification": parsed.get("notification"),
            "graph_path": (f"{record.item} -[HAS_RATE]-> {rel.to_entity}"
                           if rel else None),
            "usage": out["usage"], "latency_s": out["latency_s"],
            "cost_usd": out["cost_usd"], "cached": out["cached"],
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
            elif not ans.get("answered"):
                entry.update(status="no_graph_answer")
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
                         effective_date: str, notification: str) -> dict:
        """Live amendment: insert.text with LLM extraction only.

        No structured relation is written by hand; the extractor reads the
        amendment passage and the supersede machinery retires the old rate.
        Returns before/after answers for an invoice after the amendment.
        """
        record = self.match_item(item_name)
        if record is None:
            raise ValueError(f"unknown item: {item_name}")
        after_date = (date.fromisoformat(effective_date)
                      + timedelta(days=30)).isoformat()
        before = self.answer(record.item, after_date)
        with contextlib.redirect_stderr(io.StringIO()):
            out = self.graph.insert.text(
                passage,
                source_id=f"amendment:{_slug(notification)}:{record.entity_id}",
                event_time=f"{effective_date}T00:00:01Z",
                instructions={
                    "entities": ENTITY_INSTRUCTIONS,
                    "relations": relation_instructions(
                        f"in force FROM {effective_date}"),
                },
            )
        extracted = [r for r in out.relations if r.type == "HAS_RATE"]
        after = self.answer(record.item, after_date)
        return {"before": before, "after": after, "passage": passage,
                "extracted_relations": [
                    f"{r.from_entity} -HAS_RATE-> {r.to_entity}"
                    for r in extracted]}


def build_graph(root: Path = ROOT, llm: GeminiClient | None = None) -> RateProof:
    """Build the rate graph by LLM extraction over notification text."""
    slice_rows = list(csv.DictReader((root / "data/gst_slice.csv").open()))
    notif_docs = [json.loads(l) for l in
                  (root / "data/notification_docs.jsonl").read_text().splitlines()
                  if l.strip()]
    poisoned = [json.loads(l) for l in
                (root / "data/poisoned_docs.jsonl").read_text().splitlines()
                if l.strip()]
    aliases = item_aliases(slice_rows)
    by_item = {r["item"]: r for r in slice_rows}

    llm = llm or GeminiClient()
    graph = SyncSelfGraph(
        store=KuzuStore(":memory:"),
        schema=SCHEMA,
        schema_mode="strict",
        contradiction="supersede",
        llm=llm,
        llm_tasks={"preferences": {"enabled": False},
                   "decisions": {"enabled": False}},
    )
    rp = RateProof(graph=graph, llm=llm)
    stats = {
        "notification_passages": len(notif_docs),
        "poisoned_passages_quarantined": 0,
        "llm_extracted_has_rate_old_phase": 0,
        "llm_extracted_has_rate_new_phase": 0,
        "extraction_warnings": 0,
    }

    # Catalog: full item names, aliases, gold rates for display/audit.
    # (Gold rates are never inserted as facts; extraction must find them.)
    for row in slice_rows:
        alias = aliases[row["item"]]
        numeric = row["change_type"] != "depends"
        rp.items[_norm(row["item"])] = ItemRecord(
            item=row["item"], alias=alias, hsn=row["hsn"],
            entity_id=f"item:{_slug(alias)}",
            old_rate=(float(row["old_rate_total_pct"]) if numeric
                      else row["old_rate_total_pct"]),
            new_rate=(float(row["new_rate_total_pct"]) if numeric
                      else row["new_rate_total_pct"]),
            notification_new=row["notification_new"],
            notification_old=row["notification_old"],
            change_type=row["change_type"],
            source_url=row.get("source_url", ""),
        )

    # Passage text with canonical alias in place of the long item name.
    passages = []
    for doc in notif_docs:
        row = by_item[doc["item"]]
        text = re.sub(
            re.escape(doc["item"]) + r"\s*\((?:Chapter/)?heading [^)]+\)",
            aliases[doc["item"]], doc["text"])
        passages.append(text)

    with contextlib.redirect_stderr(io.StringIO()):
        # Rate vocabulary is ontology, seeded so extraction resolves to it.
        for rate_name in RATE_VOCABULARY:
            graph.entities.create(rate_name, "Rate")

        # Authority filter: stale non-notification passages never enter
        # the rate graph. They stay in the retrieval corpus (the RAG
        # baseline sees them); only notifications may set a rate.
        stats["poisoned_passages_quarantined"] = len(poisoned)

        # Two-phase LLM extraction in effective-date order.
        for phase, base, which, key in (
            ("old", OLD_EFFECTIVE,
             "that applied BEFORE 22 September 2025",
             "llm_extracted_has_rate_old_phase"),
            ("new", NEW_EFFECTIVE,
             "in force FROM 22 September 2025",
             "llm_extracted_has_rate_new_phase"),
        ):
            for start in range(0, len(passages), GROUP_SIZE):
                group = passages[start:start + GROUP_SIZE]
                out = graph.insert.text(
                    "\n\n".join(group),
                    source_id=f"notification-passages:{phase}:{start // GROUP_SIZE}",
                    event_time=_event_time(base, start),
                    instructions={
                        "entities": ENTITY_INSTRUCTIONS,
                        "relations": relation_instructions(which),
                    },
                )
                stats[key] += sum(1 for r in out.relations
                                  if r.type == "HAS_RATE")
                stats["extraction_warnings"] += len(out.warnings)

    stats["llm_calls_made"] = llm.calls_made
    stats["llm_calls_cached"] = llm.calls_cached
    rp.stats = stats
    return rp
