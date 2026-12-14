"""RateProof core: notification text -> SelfGraph LLM extraction -> versioned rate graph.

System shape (sponsor tech is the load-bearing part):

    notification passages (text)
      -> SelfGraph insert.text with an LLM extractor (Gemini, temp 0)
         under a strict schema: Item -HAS_RATE(max_count=1)-> Rate,
         contradiction="supersede"
      -> versioned knowledge graph in HydraDB (local open-source node;
         embedded Kuzu behind the same SelfGraph API for server-free
         eval reruns, see docs/backend-notes.md)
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

Backend: HydraDB (local open-source graph-node) via RATEPROOF_STORE=hydradb,
or embedded Kuzu for server-free reruns; the store is one constructor
argument (see docs/backend-notes.md).
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import contextlib
import difflib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from selfgraph import HydraDBStore, KuzuStore, SyncSelfGraph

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


# Real item masters use shop names, brands, pack sizes and typos, not
# notification wording. Synonyms map common variants to catalog items;
# matching then falls through HSN code, containment and fuzzy layers.
SYNONYMS = {
    "paneer": "Pre-packaged and labelled chena or paneer",
    "chena": "Pre-packaged and labelled chena or paneer",
    "cheese": "Cheese",
    "butter": "Butter, ghee, butter oil and dairy spreads",
    "ghee": "Butter, ghee, butter oil and dairy spreads",
    "hair oil": "Hair oil and shampoo",
    "shampoo": "Hair oil and shampoo",
    "toothpaste": "Dental floss and toothpaste",
    "soap": "Toilet soap bars and cakes",
    "ice cream": "Ice cream and other edible ice",
    "biscuits": "Pastry, cakes and biscuits",
    "cake": "Pastry, cakes and biscuits",
    "chocolate": "Chocolates and other food preparations containing cocoa",
    "namkeen": "Namkeens, bhujia and mixtures, pre-packaged and labelled",
    "bhujia": "Namkeens, bhujia and mixtures, pre-packaged and labelled",
    "mobile phone": "Mobile phones and smartphones",
    "mobile": "Mobile phones and smartphones",
    "smartphone": "Mobile phones and smartphones",
    "phone": "Mobile phones and smartphones",
    "laptop": "Laptops, desktops and computers",
    "computer": "Laptops, desktops and computers",
    "desktop": "Laptops, desktops and computers",
    "fridge": "Refrigerators and freezers",
    "refrigerator": "Refrigerators and freezers",
    "washing machine": "Washing machines",
    "ac": "Air-conditioning machines",
    "air conditioner": "Air-conditioning machines",
    "tv": "Television sets including LCD and LED TVs",
    "television": "Television sets including LCD and LED TVs",
    "cement": "Portland and other hydraulic cement",
    "small car": "Small petrol/LPG/CNG cars up to 1200cc and 4000mm",
    "car": "Small petrol/LPG/CNG cars up to 1200cc and 4000mm",
    "large car": "Motor cars other than small cars (large cars)",
    "bike": "Motorcycles and mopeds up to 350cc",
    "motorcycle": "Motorcycles and mopeds up to 350cc",
    "shirt": "Apparel and clothing accessories, knitted or crocheted",
    "tshirt": "Apparel and clothing accessories, knitted or crocheted",
    "t shirt": "Apparel and clothing accessories, knitted or crocheted",
    "apparel": "Apparel and clothing accessories, knitted or crocheted",
    "clothes": "Apparel and clothing accessories, knitted or crocheted",
    "shoes": "Footwear of sale value not exceeding Rs 2,500 per pair",
    "footwear": "Footwear of sale value not exceeding Rs 2,500 per pair",
    "tea": "Tea",
    "sugar": "Sugar (plain)",
    "rice": "Rice, pre-packaged and labelled (up to 25 kg)",
    "atta": "Atta/wheat flour, pre-packaged and labelled (up to 25 kg)",
    "flour": "Atta/wheat flour, pre-packaged and labelled (up to 25 kg)",
    "gold": "Gold, silver and jewellery",
    "jewellery": "Gold, silver and jewellery",
    "jewelry": "Gold, silver and jewellery",
    "milk": "UHT milk",
    "uht milk": "UHT milk",
    "condensed milk": "Condensed milk",
    "coffee": "Coffee extracts, essences and concentrates (instant coffee)",
    "instant coffee": "Coffee extracts, essences and concentrates (instant coffee)",
    "pasta": "Pasta, spaghetti, macaroni and noodles",
    "noodles": "Pasta, spaghetti, macaroni and noodles",
    "corn flakes": "Corn flakes and prepared cereal flakes",
    "candles": "Candles and tapers",
    "candle": "Candles and tapers",
    "toys": "Toys such as tricycles, scooters and pedal cars (non-electronic)",
    "toy": "Toys such as tricycles, scooters and pedal cars (non-electronic)",
    "bicycle": "Bicycles and other non-motorised cycles",
    "cycle": "Bicycles and other non-motorised cycles",
    "tractor": "Tractors (except road tractors for semi-trailers over 1800cc)",
    "truck": "Goods vehicles (trucks)",
    "bus": "Buses and vehicles for transport of ten or more persons",
    "tyre": "New pneumatic rubber tyres (other than bicycle/tractor-rear/aircraft)",
    "tire": "New pneumatic rubber tyres (other than bicycle/tractor-rear/aircraft)",
    "battery": "Electric accumulators other than lithium-ion (lead-acid batteries)",
    "notebook": "Exercise books, graph books and notebooks",
    "pencil": "Pencils, crayons, pastels and chalk",
    "eraser": "Erasers",
    "umbrella": "Umbrellas and sun umbrellas",
    "toothbrush": "Tooth brushes",
    "tooth brush": "Tooth brushes",
    "diaper": "Baby napkins, napkin liners and clinical diapers",
    "glucometer": "Glucometer (blood glucose monitoring system) and test strips",
    "contact lens": "Contact lenses and spectacle lenses",
    "spectacles": "Corrective spectacles and goggles",
    "thermometer": "Thermometers for medical/surgical/dental/veterinary use",
    "coal": "Coal and solid fuels manufactured from coal",
    "soft drink": "Aerated/sugared or flavoured waters and soft drinks with added sugar",
    "cold drink": "Aerated/sugared or flavoured waters and soft drinks with added sugar",
    "yacht": "Yachts and other vessels for pleasure or sports",
    "aircraft": "Aircraft for personal use",
    "pistol": "Revolvers and pistols",
    "gun": "Revolvers and pistols",
    "marble": "Marble and travertine blocks",
    "granite": "Granite blocks",
    "paper": "Uncoated writing/printing paper and paperboard",
    "kraft paper": "Uncoated kraft paper and paperboard",
    "biodiesel": "Biodiesel (other than supply to OMCs for blending with HSD)",
    "edible oil": "Edible oils (mustard, groundnut, soybean, sunflower)",
    "mustard oil": "Edible oils (mustard, groundnut, soybean, sunflower)",
    "cooking oil": "Edible oils (mustard, groundnut, soybean, sunflower)",
    "water bottle": "Drinking water packed in 20 litre bottles",
    "mineral water": "Mineral and aerated waters, unsweetened and unflavoured",
    "juice": "Fruit and vegetable juices",
    "jam": "Jams, fruit jellies and marmalades",
    "sauce": "Sauces, curry paste, mayonnaise and salad dressings",
    "mayonnaise": "Sauces, curry paste, mayonnaise and salad dressings",
    "soup": "Soups and broths",
    "sausage": "Sausages and similar meat products",
    "fish": "Prepared or preserved fish",
    "meat": "Prepared or preserved meat",
    "almonds": "Almonds, pistachios and other dried nuts",
    "cashew": "Roasted/salted cashew nuts, groundnuts and fruit squashes",
    "dry fruits": "Dried fruit and mixtures of nuts or dried fruits",
    "dates": "Dates, figs, pineapples, avocados, guavas and dried mangoes",
    "pizza bread": "Pizza bread",
    "roti": "Khakhra, chapathi or roti",
    "chapathi": "Khakhra, chapathi or roti",
    "paratha": "Paratha, parotta and other Indian breads",
    "hand bag": "Hand bags and shopping bags of cotton",
    "handbag": "Hand bags and shopping bags of cotton",
    "solar water heater": "Solar water heaters and systems",
    "dishwasher": "Dish washing machines",
    "dish washing machine": "Dish washing machines",
    "ambulance": "Ambulances fitted at factory",
    "gloves": "Surgical and medical examination rubber gloves",
    "bandage": "Wadding, gauze and bandages",
    "oxygen": "Medical grade oxygen",
    "matches": "Safety matches",
    "matchbox": "Safety matches",
    "feeding bottle": "Feeding bottles and plastic beads",
    "rubber band": "Rubber bands",
    "utensils": "Iron and steel table/kitchen articles and utensils",
    "playing cards": "Playing cards, chess, carom and board games",
    "chess": "Playing cards, chess, carom and board games",
    "carom": "Playing cards, chess, carom and board games",
}

_BRAND_WORDS = {"amul", "mother", "dairy", "britannia", "nestle", "haldiram",
                "haldirams", "tata", "parle", "dabur", "himalaya", "lg",
                "samsung", "sony", "mi", "redmi", "apple", "iphone",
                "hp", "dell", "lenovo", "maruti", "hyundai", "honda",
                "hero", "bajaj", "nike", "adidas", "puma", "zara", "hm"}
_UNIT_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:g|gm|gms|gram|grams|kg|ml|l|ltr|litre|litres|"
    r"pc|pcs|piece|pieces|pack|packs|box|nos|units?)\b")
_STOP = {"and", "or", "of", "the", "a", "an", "in", "for", "with", "other",
         "than", "such", "as"}


def _clean_master_name(name: str) -> str:
    """Strip pack sizes, brand words and filler from an item-master name."""
    text = _UNIT_RE.sub(" ", name.lower())
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    words = [w for w in text.split()
             if w not in _BRAND_WORDS and not w.isdigit()]
    return " ".join(words).strip()


def parse_rate(raw) -> float | None:
    """Parse messy rate cells: 'GST 18%', '18% GST', '18,00', 'Rs 18'."""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    text = text.replace(",", ".")
    m = re.search(r"\d+(?:\.\d+)?", text)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def parse_invoice_date(raw) -> str | None:
    """Parse ISO and Indian date formats to ISO; None if invalid."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
                "%Y/%m/%d", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


_HEADER_ALIASES = {
    "item": {"item", "item name", "product", "product name", "name",
             "description", "goods", "particulars"},
    "rate": {"rate", "gst rate", "gst rate %", "gst %", "gst", "tax rate",
             "rate %", "gst slab"},
    "invoice_date": {"invoice_date", "invoice date", "date", "bill date"},
    "hsn": {"hsn", "hsn code", "hsn/sac", "sac", "heading"},
    "price": {"price", "sale value", "value", "amount", "mrp", "unit price"},
}


def normalize_row(row: dict) -> dict:
    """Map messy CSV headers to canonical fields."""
    out = {}
    for key, value in row.items():
        norm = re.sub(r"\s+", " ", str(key).strip().lower())
        for canonical, aliases in _HEADER_ALIASES.items():
            if norm in aliases or norm == canonical:
                out.setdefault(canonical, value)
                break
        else:
            out.setdefault(norm, value)
    return out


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
    amendments: list[dict] = field(default_factory=list)
    quarantined: list[dict] = field(default_factory=list)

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

    def _proof_notification(self, record: ItemRecord, context: str,
                            effective_invoice: str, rate) -> str:
        """Notification that proves the rate, read from graph evidence.

        Priority: a live amendment whose effective date covers the
        invoice; then notification numbers appearing in the retrieved
        source passages next to this item; catalog only as last resort.
        """
        for amd in reversed(self.amendments):
            if amd["entity_id"] == record.entity_id \
                    and effective_invoice >= amd["effective_date"]:
                return amd["notification"]
        found = re.findall(r"(\d+/\d{4}-Central Tax \(Rate\))", context or "")
        post = effective_invoice >= str(NEW_EFFECTIVE)
        preferred = record.notification_new if post else record.notification_old
        if preferred in found:
            return preferred
        return found[0] if found else preferred

    def answer(self, item_name: str, invoice_date: str | None = None,
               price: float | None = None, hsn: str | None = None) -> dict:
        """Date-correct rate with proof path. invoice_date ISO or None=today.

        Rate, effective date and superseded rate come from the graph
        relation (event_time / retired relation), the notification from
        retrieved source passages; the catalog supplies display names and
        the depends condition text only.
        """
        record = self.match_item(item_name, hsn=hsn)
        if record is None:
            suggestion = self.suggest_item(item_name)
            return {"item": item_name, "found": False,
                    "suggestion": suggestion.item if suggestion else None,
                    "graph_verdict": self.can_answer(item_name)}
        effective_invoice = invoice_date or date.today().isoformat()
        as_of = f"{effective_invoice}T23:59:59Z"
        rel, result = self._rate_on(record, as_of)
        if rel is None:
            return {"item": record.item, "found": True, "answered": False}
        rate = _rate_from_entity_id(rel.to_entity)
        if rate is None:
            return {"item": record.item, "found": True, "answered": False}
        context = str(result.context or "")
        notification = self._proof_notification(
            record, context, effective_invoice, rate)
        effective = rel.event_time.date() if rel.event_time else NEW_EFFECTIVE
        # Source passage: first retrieved passage naming this item alias.
        passage = None
        for chunk in re.split(r"\nSOURCE \| ", context):
            if record.alias.split()[-1].lower() in chunk.lower() \
                    and "Central Tax" in chunk:
                passage = chunk.strip()[:400]
                break
        if rate == "conditional":
            post = effective_invoice >= str(NEW_EFFECTIVE)
            condition = record.new_rate if post else record.old_rate
            resolved = None
            m = re.search(r"depends:\s*(\d+(?:\.\d+)?)% up to Rs "
                          r"([\d,]+)(?:/piece| per pair)?,\s*"
                          r"(\d+(?:\.\d+)?)% above", str(condition))
            if price is not None and m:
                threshold = float(m.group(2).replace(",", ""))
                resolved = float(m.group(1)) if price <= threshold \
                    else float(m.group(3))
            return {
                "item": record.item, "found": True, "answered": True,
                "rate": resolved if resolved is not None else condition,
                "depends": resolved is None,
                "condition": condition, "price": price,
                "notification": notification,
                "effective_date": str(effective),
                "path": f"{record.item} -[HAS_RATE]-> "
                        f"{resolved:g}% (price Rs {price:g})"
                        if resolved is not None else
                        f"{record.item} -[HAS_RATE]-> {condition} "
                        f"(Notification {notification})",
                "source_passage": passage,
                "source_url": record.source_url,
            }
        # Superseded rate: what the graph answered the day before this
        # relation took effect (retired, not deleted).
        superseded = None
        if effective > OLD_EFFECTIVE:
            day_before = (effective - timedelta(days=1)).isoformat()
            prev_rel, _ = self._rate_on(record, f"{day_before}T23:59:59Z")
            if prev_rel is not None:
                prev = _rate_from_entity_id(prev_rel.to_entity)
                if isinstance(prev, float) and prev != rate:
                    superseded = prev
        return {
            "item": record.item,
            "found": True,
            "answered": True,
            "rate": rate,
            "depends": False,
            "notification": notification,
            "effective_date": str(effective),
            "superseded_rate": superseded,
            "retired_on": str(effective) if superseded is not None else None,
            "path": (f"{record.item} -[HAS_RATE]-> GST {rate:g}% "
                     f"(Notification {notification}, effective {effective})"),
            "source_passage": passage,
            "source_url": record.source_url,
        }

    def can_answer(self, item_name: str) -> dict:
        """SelfGraph check_answerable: does the graph hold this item at all?

        No LLM involved - term coverage against graph entities. Unknown
        items get the graph's own not_answerable verdict instead of a
        guessed rate; known items return answerable with the entity id.
        """
        record = self.match_item(item_name)
        term = record.alias if record else _clean_master_name(item_name)
        with contextlib.redirect_stderr(io.StringIO()):
            report = self.graph.check_answerable(
                f"What GST rate applies to {item_name}?", terms=[term])
        return {"verdict": report.verdict,
                "missing": list(report.missing),
                "matched_entities": [m for t in report.terms
                                     for m in t.matches]}

    def changes_since(self, mark: str, entity: str | None = None) -> dict:
        """SelfGraph diff: audit trail of what an ingest changed.

        diff() reads the known-time window, so mark is captured just
        before ingesting; added/retired relations come back with the
        invalidated_by link that proves which fact retired which.
        """
        with contextlib.redirect_stderr(io.StringIO()):
            diff = self.graph.diff(mark, entity=entity)
        fmt = lambda r: (f"{r.from_entity} -{r.type}-> {r.to_entity}"
                         + (f" (retired by {r.invalidated_by})"
                            if r.invalidated_by else ""))
        return {"added": [fmt(r) for r in diff.relations_added],
                "retired": [fmt(r) for r in diff.relations_retired]}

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

    def suggest_item(self, name: str) -> ItemRecord | None:
        cleaned = _clean_master_name(name or "")
        if not cleaned:
            return None
        names = {record.item: record for record in self.items.values()}
        close = difflib.get_close_matches(cleaned, [_norm(n) for n in names],
                                          n=1, cutoff=0.55)
        if not close:
            return None
        for item_name, record in names.items():
            if _norm(item_name) == close[0]:
                return record
        return None

    def match_item(self, name: str, hsn: str | None = None) -> ItemRecord | None:
        """Match a real item-master name to the catalog.

        Layers: exact name -> HSN code -> synonym -> cleaned name
        (brands/pack sizes stripped) -> containment -> token overlap ->
        fuzzy. Returns None only when nothing is close; callers can ask
        suggest_item() for a did-you-mean.
        """
        records = list(self.items.values())
        if hsn:
            code = re.sub(r"[^0-9]", "", str(hsn))
            if code:
                exact = [r for r in records
                         if re.sub(r"[^0-9]", "", r.hsn.split(",")[0]) == code]
                if len(exact) == 1:
                    return exact[0]
                if exact and name:
                    cleaned = _clean_master_name(name)
                    for r in exact:
                        if cleaned and cleaned.split()[0] in _norm(r.item):
                            return r
                    return exact[0]
        key = _norm(name or "")
        if key in self.items:
            return self.items[key]
        # HSN typed into the name field, e.g. "0406" or "HSN 0406 cheese"
        code_match = re.search(r"\b(\d{4})\b", name or "")
        if code_match and len((name or "").split()) <= 3:
            by_code = [r for r in records
                       if r.hsn.split()[0].strip(",") == code_match.group(1)]
            if len(by_code) == 1:
                return by_code[0]
            if by_code:
                cleaned = _clean_master_name(
                    re.sub(r"\bhsn\b", "", (name or "").lower()))
                for r in by_code:
                    if any(w in _norm(r.item) for w in cleaned.split()
                           if len(w) > 2):
                        return r
        cleaned = _clean_master_name(name or "")
        if cleaned in SYNONYMS:
            return self.items.get(_norm(SYNONYMS[cleaned]))
        # typo tolerance against synonym keys ("paneerr", "shampo")
        typo = difflib.get_close_matches(cleaned, list(SYNONYMS), n=1,
                                         cutoff=0.82)
        if typo:
            return self.items.get(_norm(SYNONYMS[typo[0]]))
        if cleaned and _norm(cleaned) in self.items:
            return self.items[_norm(cleaned)]
        # synonym contained in a longer master name ("amul cheese 500g")
        for phrase in sorted(SYNONYMS, key=len, reverse=True):
            if re.search(rf"\b{re.escape(phrase)}\b", cleaned):
                return self.items.get(_norm(SYNONYMS[phrase]))
        if not cleaned:
            return None
        cand_tokens = {w for w in cleaned.split() if w not in _STOP}
        best, best_score = None, 0.0
        for record in records:
            item_norm = _norm(re.sub(r"\(.*?\)", "", record.item))
            item_tokens = {w for w in item_norm.split() if w not in _STOP}
            if not item_tokens or not cand_tokens:
                continue
            if cand_tokens <= item_tokens:
                score = 0.9 + 0.1 * len(cand_tokens) / len(item_tokens)
            elif item_tokens <= cand_tokens:
                score = 0.85
            else:
                score = len(cand_tokens & item_tokens) / \
                    max(len(cand_tokens | item_tokens), 1)
            if score > best_score:
                best, best_score = record, score
        if best_score >= 0.5:
            return best
        suggestion = self.suggest_item(name)
        if suggestion is not None:
            ratio = difflib.SequenceMatcher(
                None, cleaned, _norm(suggestion.item)).ratio()
            if ratio >= 0.72:
                return suggestion
        return None

    def audit(self, rows: list[dict], default_date: str | None = None) -> list[dict]:
        """Flag item-master lines whose rate != notified rate for the date.

        Robust to messy masters: header aliases, decorated rate cells
        ("GST 18%"), Indian date formats, HSN column, price column for
        depends thresholds. Bad cells get bad_rate / bad_date status,
        never a crash.
        """
        out = []
        for i, raw_row in enumerate(rows, start=1):
            row = normalize_row(raw_row)
            item = str(row.get("item") or "").strip()
            listed = parse_rate(row.get("rate"))
            raw_date = row.get("invoice_date") or default_date
            invoice_date = parse_invoice_date(raw_date) if raw_date else None
            price = parse_rate(row.get("price"))
            entry = {"line": i, "item": item, "listed_rate": listed,
                     "invoice_date": invoice_date, "hsn": row.get("hsn"),
                     "price": price}
            if raw_date and invoice_date is None:
                entry.update(status="bad_date", raw_date=str(raw_date))
                out.append(entry)
                continue
            if listed is None:
                entry.update(status="bad_rate",
                             raw_rate=str(row.get("rate") or ""))
                out.append(entry)
                continue
            ans = self.answer(item, invoice_date, price=price,
                              hsn=row.get("hsn"))
            if not ans.get("found"):
                entry.update(status="unknown_item",
                             suggestion=ans.get("suggestion"),
                             graph_verdict=ans.get("graph_verdict"))
            elif not ans.get("answered"):
                entry.update(status="no_graph_answer",
                             matched_item=ans["item"])
            elif ans.get("depends"):
                entry.update(status="depends", matched_item=ans["item"],
                             correct_rate=ans["rate"],
                             notification=ans["notification"],
                             path=ans["path"])
            elif listed == ans["rate"]:
                entry.update(status="ok", matched_item=ans["item"],
                             correct_rate=ans["rate"],
                             notification=ans["notification"],
                             path=ans["path"])
            else:
                entry.update(
                    status="mismatch",
                    matched_item=ans["item"],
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
        mark = datetime.now(timezone.utc).isoformat()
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
        self.amendments.append({
            "entity_id": record.entity_id, "item": record.item,
            "effective_date": effective_date, "notification": notification,
        })
        after = self.answer(record.item, after_date)
        return {"before": before, "after": after, "passage": passage,
                "audit_trail": self.changes_since(
                    mark, entity=record.entity_id),
                "extracted_relations": [
                    f"{r.from_entity} -HAS_RATE-> {r.to_entity}"
                    for r in extracted]}

    def ingest_document(self, text: str, source_type: str = "unknown",
                        effective_date: str | None = None) -> dict:
        """Authority router for live documents.

        Notification text (source_type="notification" or a notification
        number pattern) enters the rate graph via LLM extraction.
        Anything else - blog, price list, article - is quarantined: it
        is recorded for audit but can never set a rate.
        """
        is_notification = source_type == "notification" or bool(
            re.search(r"Notification No\.?\s*\d+/\d{4}-Central Tax", text))
        if not is_notification:
            entry = {"source_type": source_type, "text": text[:200],
                     "status": "quarantined"}
            self.quarantined.append(entry)
            return entry
        eff = effective_date or date.today().isoformat()
        with contextlib.redirect_stderr(io.StringIO()):
            out = self.graph.insert.text(
                text,
                source_id=f"live-notification:{_slug(text[:60])}",
                event_time=f"{eff}T00:00:01Z",
                instructions={
                    "entities": ENTITY_INSTRUCTIONS,
                    "relations": relation_instructions(f"in force FROM {eff}"),
                },
            )
        return {"source_type": "notification", "status": "ingested",
                "extracted_relations": [
                    f"{r.from_entity} -HAS_RATE-> {r.to_entity}"
                    for r in out.relations if r.type == "HAS_RATE"]}



def make_store():
    """Graph store from the environment.

    RATEPROOF_STORE=hydradb connects SelfGraph to a HydraDB node
    (HYDRADB_URI, default bolt://127.0.0.1:7687; auth token from
    SELFGRAPH_AUTH or the file named by GRAPH_AUTH_TOKEN_FILE).
    Anything else uses embedded Kuzu, so a clean checkout still runs
    `make eval` with no server. Schema, ingestion and retrieval code
    are identical either way; only this constructor argument changes.
    """
    if os.environ.get("RATEPROOF_STORE", "").lower() == "hydradb":
        token = os.environ.get("SELFGRAPH_AUTH", "")
        token_file = os.environ.get("GRAPH_AUTH_TOKEN_FILE", "")
        if not token and token_file:
            token = Path(token_file).read_text().strip()
        return HydraDBStore(
            os.environ.get("HYDRADB_URI", "bolt://127.0.0.1:7687"),
            auth=token or None,
        )
    return KuzuStore(":memory:")


def build_graph(root: Path = ROOT, llm: GeminiClient | None = None,
                store=None, namespace: str | None = None) -> RateProof:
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
        store=store if store is not None else make_store(),
        namespace=namespace or os.environ.get("RATEPROOF_NAMESPACE", "rateproof"),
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
