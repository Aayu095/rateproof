# GST slice — README (RateProof gold dataset)

As-of pinning: rates are pinned to the 22 September 2025 changeover only.
"Old" = total GST in force immediately before 22 Sep 2025 (Notification
No. 01/2017-Central Tax (Rate) regime, as amended up to then).
"New" = total GST from 22 Sep 2025 (Notification No. 9/2025-Central Tax
(Rate) dated 17 Sep 2025 for taxable goods; Notification No. 10/2025-Central
Tax (Rate) for nil/exempt goods). Later amendments are NOT folded in (see
Limitations).

## CGST half-rate trap — how handled
Notification 9/2025 states only the CGST half: Schedule I 2.5%, Schedule II
9%, Schedule III 20%, Schedule IV 1.5%, Schedule V 0.125%, Schedule VI
0.75%, Schedule VII 14%. Total GST on an invoice = double (5 / 18 / 40 /
3 / 0.25 / 1.5 / 28%). Every rate in `gst_slice.csv`
(`old_rate_total_pct`, `new_rate_total_pct`), in question gold answers, and
in both doc files is the TOTAL rate. The PIB Annexure-I table used as the
primary source already states total rates ("From / To"), so no doubling was
applied to it; doubling was used only to sanity-check schedule membership
in reproductions of the notification text.

## Sources used (actually read, 13 Dec 2026)
Official:
- PIB press release, "Recommendations of the 56th Meeting of the GST
  Council" (3 Sep 2025), Annexure-I HSN-wise From/To table (391 entries)
  and Annexure-II sector tables, incl. the "change in value, no change in
  rate" threshold tables:
  https://www.pib.gov.in/PressReleasePage.aspx?PRID=2163555
  — source for 168 of 178 rows (`source_quality=official`). It also states
  the 22 Sep 2025 implementation date and the tobacco/pan-masala deferral.
- PIB explainer, "GST Reforms 2025" (4 Sep 2025), sector summary used as a
  cross-check only:
  https://www.pib.gov.in/PressNoteDetails.aspx?NoteId=155151&ModuleId=3&reg=6&lang=1

Secondary (reproductions / summaries, used where the official annexure
does not list a row — mainly unchanged controls, which by definition are
absent from a change list):
- TaxGuru reproduction of Notification 9/2025 full text (schedule structure,
  CGST half-rates, supersession of 01/2017, spot entries):
  https://taxguru.in/goods-and-service-tax/govt-notifies-revised-gst-rates-wide-array-goods-wef-22nd-sep-2025.html
- ETCFO/Economic Times full new-rate list (22 Sep 2025), cross-check of new
  rates and the tobacco asterisk/deferral:
  https://cfo.economictimes.indiatimes.com/news/tax-legal-accounting/new-gst-rates-take-effect-today-full-list-of-items-with-updated-gst-rates-what-is-cheaper-dearer-after-gst-rate-changes-check-now/124036663?utm_source=tagListing&utm_medium=tagListing
- Electronics unchanged controls (mobile/laptop/fridge/washing machine
  18% before and after): https://richdaddy.in/blog/gst-on-electronics-appliances-india-2026
- Kirana unchanged controls (tea/sugar/edible oil/pre-packaged rice & atta
  5% before and after; loose staples nil):
  https://tapandbill.in/guides/kirana-bill-format/
- Gold/silver/jewellery 3% special rate (Schedule IV):
  https://intelligentgst.com/gst-rate-finder

CBIC direct PDF: searches on cbic.gov.in did not surface the 9/2025 PDF
directly; the notification text was verified through the TaxGuru
reproduction (G.S.R. 641(E), 17 Sep 2025, superseding 01/2017) and the
official PIB annexure, which agree on every row used. Rows are therefore
labelled "official" when the old→new pair appears in PIB Annexure-I/II,
and "secondary" otherwise (10 rows, all unchanged controls).

## Verification method
1. Each slice row was taken from a single Annexure-I line (HSN, description,
   From, To) — no rate was inferred from slab logic alone.
2. New rates spot-checked against the ETCFO new-rate list and the TaxGuru
   notification reproduction (schedule membership).
3. Unchanged controls: absence from Annexure-I plus an explicit
   before/after statement in a secondary source (or, for footwear over
   Rs 2,500, PIB's own "no change in rate (18%)" table — that row is
   official).
4. Depends rows combine Annexure-I above-threshold lines (12%→18% over
   Rs 2,500) with PIB's "no change in rate (5%)" table (up to Rs 2,500);
   the old Rs 1,000 threshold is from PIB's textile release (threshold
   raised Rs 1,000 → Rs 2,500).

## Slice composition (178 rows)
- fall: 141 (12→5: 84, 18→5: 27, 28→18: 20, 12→0: 4, 5→0: 5, 18→0: 1)
- rise: 23 (28→40: 11, 18→40: 1, 5→18: 3, 12→18: 8)
- unchanged: 11 (18→18: 5, 5→5: 5, 3→3: 1)
- depends: 3 (apparel Ch. 61, apparel Ch. 62, made-up textiles Ch. 63;
  5% up to Rs 2,500/piece, 18% above, from 22 Sep 2025)
- source_quality: official 168, secondary 10

Files:
- `gst_slice.csv` — 178 rows, columns as specified. Depends rows carry
  text in the rate columns ("depends: 5% up to Rs 2,500/piece, 18% above")
  rather than a misleading single number.
- `gst_questions.csv` — 140 questions. Generation rule (deterministic):
  all 23 rise + 11 unchanged + 3 depends rows, plus 103 fall rows evenly
  spread across the fall list; questions alternate pre/post period
  (70 pre, 70 post) with invoice dates cycled from fixed pre dates
  (2025-03-20…2025-09-21) and post dates (2025-09-22…2026-01-10);
  gold = old total rate for pre dates, new total rate for post dates
  (depends string for depends rows). No question date is after
  2026-01-10, so no later amendment can contaminate a gold answer.
- `notification_docs.jsonl` — 178 authority passages (one per slice row),
  dated 2025-09-17, stating new total rate, notification number and
  22 Sep 2025 effective date, plus the pre-change rate. Wording is ours;
  facts trace to the row's source.
- `poisoned_docs.jsonl` — 40 passages stating STALE pre-Sep-2025 rates for
  changed items, in blog / price-list / CA-article style, dated
  2024-02-11…2025-09-05. **These are synthetic test fixtures**
  (`synthetic_fixture: true` on every line), written to simulate a real
  stale corpus; they are not claimed to be real pages. The stale rate in
  each is the item's real old rate from the slice.

## Known limitations
- Tobacco / pan masala / bidis EXCLUDED entirely: Annexure-I marks them
  with an asterisk — they stayed at 28% + compensation cess on 22 Sep 2025
  and moved only on 1 Feb 2026 (pan masala/tobacco 40%, biris 18%, cess
  withdrawn; Notification 19/2025). Including them with a Sep-2025
  effective date would be wrong; a separate Feb-2026 slice can add them.
- Compensation cess: old 28% rows for cars/aerated drinks formerly also
  bore cess, withdrawn 22 Sep 2025. Slice records GST rate only, not cess.
- Conditions ride along in item names/notes (pre-packaged & labelled,
  engine capacity/length caps, sale-value thresholds, exclusions). A bare
  item name without its condition can be rate-ambiguous in the real
  notification (e.g. plain sugar 5% unchanged vs flavoured refined sugar
  12→5; loose rice nil vs pre-packaged rice 5%).
- Nil rows are under the exemption notification 10/2025, not 9/2025;
  `notification_new` says so per row.
- Later amendments exist after the pin date (tobacco 1 Feb 2026; further
  rate notifications reported in 2026, e.g. 01/2026, 02/2026, 06/2026 and
  Oct/Nov 2026 changes). This slice deliberately does not reflect them;
  any "as of" date after Jan 2026 needs re-verification row by row.
- HSNs are as printed in Annexure-I (often 4-digit headings, sometimes
  chapters or ranges) — not expanded to 8-digit tariff items.
- Secondary rows (10 unchanged controls) rest on reputable summaries, not
  on a line in an official change table; they are the rows to re-verify
  first if the CBIC PDF becomes reachable.
