"""Extract romanized anchors and source-preserving contexts for human review."""

import argparse
import bisect
from collections import defaultdict
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tomllib
import unicodedata

from review_context import reading_contexts
from review_settings import read_settings
from source_mappings import verified_mappings, apply_mappings
from moe_context import enrich
from screen import apply_screening, read as read_screening, sha as screening_sha


BOUNDARY = re.compile(r"[，,。！？!?；;：:、\n]+")


def key(text):
    return unicodedata.normalize("NFC", text).casefold()


def latin(char):
    return "LATIN" in unicodedata.name(char, "")


CATALOG_TITLE = re.compile(r"台文通訊BONG報\s*\d+\s*期")
TAIL_BOILERPLATE = re.compile(
    r"(?:\n|^)(?:"
    r"#?[^\n]{0,30}專欄[，,]本文使用"
    r"|#?台文通訊BONG報\s*\d+\s*期"
    r"|#?台灣羅馬字協會\s*(?:\n+（簡稱「台羅會」）)?簡介"
    r"|歡迎捐款贊助"
    r"|#?李江却台語文教基金會\s*需要你"
    r"|◎?逐個月贊助本會"
    r"|-{10,}\s*\n+\s*(?:歡迎捐款|台文通訊BONG報|#?李江却|#?台灣羅馬字協會)"
    r").*",
    re.S,
)
HEADER_METADATA_LINE = re.compile(
    r"^(?:(?:作者|文|圖|譯|編註)\s*[：:／/]|本專欄「台羅會交流道」|台文通訊BONG報|第\d+期|-{5,}$)"
)

ROMANIZED_MIN_LATIN_CHARS = 40
ROMANIZED_MIN_LATIN_RATIO = 0.88
ROMANIZED_MIN_TONED_ANCHOR_RATIO = 0.25
FLAGGED_MIN_LATIN_RATIO = 0.60


def han(char):
    return "\u3400" <= char <= "\u9fff" or "\U00020000" <= char <= "\U000323af"


def has_tone_mark(anchor):
    return (
        any(unicodedata.category(c).startswith("M") for c in unicodedata.normalize("NFD", anchor))
        or any(c in "123456789" for c in anchor)
    )


def article_body(text):
    """Strip TSBP editorial headers/footers before measuring script balance."""
    body = TAIL_BOILERPLATE.sub("", text)
    return "\n".join(
        line.strip()
        for line in body.splitlines()
        if line.strip() and not HEADER_METADATA_LINE.match(line.strip())
    )


def romanized_article_metrics(text):
    """Measure Han vs. Latin balance on article prose (all-POJ and all-TL)."""
    body = article_body(text)
    han_chars = sum(1 for c in body if han(c))
    latin_chars = sum(1 for c in body if latin(c))
    total = han_chars + latin_chars
    raw_latin_ratio = latin_chars / total if total else 0.0
    anchors = [body[a:b] for a, b in spans(body)]
    toned = sum(1 for anchor in anchors if has_tone_mark(anchor))
    raw_toned_ratio = toned / len(anchors) if anchors else 0.0
    all_romanized = (
        latin_chars >= ROMANIZED_MIN_LATIN_CHARS
        and raw_latin_ratio >= ROMANIZED_MIN_LATIN_RATIO
        and raw_toned_ratio >= ROMANIZED_MIN_TONED_ANCHOR_RATIO
    )
    flagged = (
        latin_chars >= ROMANIZED_MIN_LATIN_CHARS
        and raw_latin_ratio >= FLAGGED_MIN_LATIN_RATIO
        and not all_romanized
    )
    return {
        "body_han_chars": han_chars,
        "body_latin_chars": latin_chars,
        "body_latin_ratio": round(raw_latin_ratio, 4),
        "toned_anchor_ratio": round(raw_toned_ratio, 4),
        "all_romanized": all_romanized,
        "flagged": flagged,
    }


def inspect_issue_articles(docs, catalog, issue, excluded_articles=()):
    """Summarize per-article script ratios for pre-harvest exclusion screening."""
    excluded_set = set(excluded_articles)
    articles, auto_excluded, flagged = [], [], []
    for doc in docs:
        metrics_row = romanized_article_metrics(doc["text"])
        if doc["id"] in excluded_set:
            status = "manual_excluded"
        elif metrics_row["all_romanized"]:
            status = "auto_excluded"
        elif metrics_row["flagged"]:
            status = "flagged"
        else:
            status = "ok"
        entry = {
            "id": doc["id"],
            "title": doc["metadata"]["title"],
            "url": doc["metadata"]["original_url"],
            "characters": len(doc["text"]),
            "status": status,
            **metrics_row,
        }
        articles.append(entry)
        if status == "auto_excluded":
            auto_excluded.append(entry)
        elif status == "flagged":
            flagged.append(entry)
    return {
        "issue": issue,
        "article_count": len(docs),
        "excluded_catalog_ids": [d["id"] for d in catalog],
        "manual_excluded_ids": sorted(excluded_set),
        "policy": {
            "min_latin_chars": ROMANIZED_MIN_LATIN_CHARS,
            "min_latin_ratio": ROMANIZED_MIN_LATIN_RATIO,
            "min_toned_anchor_ratio": ROMANIZED_MIN_TONED_ANCHOR_RATIO,
            "flagged_min_latin_ratio": FLAGGED_MIN_LATIN_RATIO,
        },
        "auto_excluded": auto_excluded,
        "flagged": flagged,
        "articles": articles,
    }


def preferred_index(root):
    spec = importlib.util.spec_from_file_location('preferred_form_lexicon', root / 'tools/lexicon.py')
    lexicon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lexicon)
    records = []
    for path, entry, digest in lexicon.entry_snapshot(root):
        # Accepted forms are valid output, so later harvests treat them as tracked.
        pairs = lexicon.output_pairs(entry)
        records.append({"id": entry["id"], "preferred_form": entry["preferred_form"], "canonical_tl": entry["canonical_tl"],
                        **({'hanji_forms': entry['hanji_forms']} if entry.get('hanji_forms') else {}),
                        **({'accepted_forms': entry['accepted_forms']} if entry.get('accepted_forms') else {}),
                        "written_forms": sorted({form for form, _ in pairs}),
                        "multi_syllable_written_forms": sorted({form for form, reading in pairs
                                                               if len(re.findall(r'[^\s-]+', reading)) >= 2}),
                        "path": str(path.relative_to(root)),
                        "sha256": digest})
    if not records:
        raise ValueError(f"No lexicon entries found under {root / 'entries'}")
    index = defaultdict(list)
    for record in records:
        for form in record['written_forms']:
            index[key(form)].append(record)
    return records, dict(index)


def apply_final_exclusions(groups, known, preferred):
    """Compare complete final spellings after MOE anchoring; never components."""
    categories = {name: set() for name in ('curated', 'tracked', 'unparseable')}
    for group in groups:
        candidates = {group['key'], *group.get('normalized_forms', [])}
        if group.get('normalized_tl'):
            candidates.add(key(group['normalized_tl']))
        matches = {}
        for candidate in sorted(candidates):
            for record in preferred.get(candidate, []):
                match = matches.setdefault(record['id'], {**record, 'matched_written_forms': []})
                if candidate not in match['matched_written_forms']:
                    match['matched_written_forms'].append(candidate)
        group['dedup_lookup_forms'] = sorted(candidates)
        group['preferred_matches'] = [matches[i] for i in sorted(matches)]
        # Exclusion sets overlap: editable ignores must not erase tracked status.
        if matches:
            categories['tracked'].add(group['key'])
        if group.get('parser_compatible') is False:
            reason, category = 'unparseable', 'unparseable'
        elif matches:
            reason, category = 'tracked_preferred_form', 'tracked'
        elif candidates & known:
            reason, category = 'curated_form', 'curated'
        else:
            reason, category = None, None
        group['exclusion_reason'] = reason
        if category:
            categories[category].add(group['key'])
    return categories['curated'], categories['tracked'], categories['unparseable']


def verified_custom_resolutions(path, records, root):
    """Publish handled requests only while the recorded entry still supports them."""
    if not path.exists() or root is None:
        return []
    resolutions = json.loads(path.read_text())
    if not isinstance(resolutions, list):
        raise ValueError('Handled custom requests must be a JSON array')
    by_id = {record['id']: record for record in records}
    result = []
    for row in resolutions:
        if not isinstance(row, dict) or not all(field in row for field in (
                'anchor_key', 'prompt', 'entry_id', 'preferred_form', 'canonical_tl')):
            raise ValueError('A handled custom request needs its exact prompt and entry identity')
        record = by_id.get(row['entry_id'])
        if record is None:
            continue
        entry = tomllib.loads((root / record['path']).read_text())
        if (entry['preferred_form'], entry['canonical_tl']) == (row['preferred_form'], row['canonical_tl']):
            result.append(row)
    return result


def spans(text):
    """Keep diacritics, numeric tones, nasalization and neutral-tone hyphens intact."""
    i = 0
    while i < len(text):
        neutral_prefix = (text.startswith("--", i) and i + 2 < len(text)
                          and latin(text[i + 2]) and (i == 0 or text[i - 1] != "-"))
        if not latin(text[i]) and not neutral_prefix:
            i += 1
            continue
        start = i
        i += 3 if neutral_prefix else 1
        while i < len(text):
            char = text[i]
            if latin(char) or unicodedata.category(char).startswith("M") or char in "0123456789":
                i += 1
            elif char == "-":
                after = i
                while after < len(text) and text[after] == "-":
                    after += 1
                if after < len(text) and latin(text[after]):
                    i = after
                else:
                    break
            elif char in "'’" and i + 1 < len(text) and latin(text[i + 1]):
                i += 1
            else:
                break
        yield start, i


def clauses(text):
    start = 0
    for match in BOUNDARY.finditer(text):
        if match.start() > start:
            yield start, match.start()
        start = match.end()
    if start < len(text):
        yield start, len(text)


def cluster_edges(text, start, end):
    return [start] + [i for i in range(start + 1, end)
                      if not unicodedata.category(text[i]).startswith("M")] + [end]


def excluded_context_spans(text, phrases):
    found = []
    for phrase in phrases:
        if not phrase:
            raise ValueError('Context exclusions must not contain an empty phrase')
        start = text.find(phrase)
        while start >= 0:
            found.append({'phrase': phrase, 'start': start, 'end': start + len(phrase)})
            start = text.find(phrase, start + 1)
    return sorted(found, key=lambda row: (row['start'], row['end'], row['phrase']))


def review_regions(text, blocked):
    ranges = merged((row['start'], row['end']) for row in blocked)
    for cs, ce in clauses(text):
        cursor = cs
        for start, end in ranges:
            if end <= cs:
                continue
            if start >= ce:
                break
            if cursor < start:
                yield cursor, min(start, ce)
            cursor = max(cursor, end)
        if cursor < ce:
            yield cursor, ce


def occurrences(doc, radius, excluded_contexts=()):
    text = doc["text"]
    blocked = excluded_context_spans(text, excluded_contexts)
    source_anchors = list(spans(text))
    for cs, ce in review_regions(text, blocked):
        clause = text[cs:ce]
        edges = cluster_edges(text, cs, ce)
        anchors = [(a, b) for a, b in source_anchors if cs <= a < b <= ce]
        for a, b in anchors:
            left = edges[max(0, bisect.bisect_left(edges, a) - radius)]
            right = edges[min(len(edges) - 1, bisect.bisect_left(edges, b) + radius)]
            for neighbor_start, neighbor_end in anchors:
                if neighbor_start < left < neighbor_end:
                    left = neighbor_start
                if neighbor_start < right < neighbor_end:
                    right = neighbor_end
            while left < a and text[left].isspace():
                left += 1
            while right > b and text[right - 1].isspace():
                right -= 1
            anchor = text[a:b]
            yield {
                "anchor": anchor, "key": key(anchor), "document_id": doc["id"],
                "title": doc["metadata"]["title"], "url": doc["metadata"]["original_url"],
                "anchor_start": a, "anchor_end": b,
                "context_start": left, "context_end": right,
                "snippet": text[left:right], "clause": clause,
                "clause_start": cs, "clause_end": ce,
                "line": text.count("\n", 0, a) + 1,
                "offset_unit": "Unicode code points in normalized corpus text",
                "mixed_clause": any(han(c) for c in clause),
                "has_tone_mark": has_tone_mark(anchor),
            }


def merged(intervals):
    result = []
    for start, end in sorted(intervals):
        if result and start <= result[-1][1]:
            result[-1][1] = max(result[-1][1], end)
        else:
            result.append([start, end])
    return result


def coverage(rows, texts, field):
    intervals = defaultdict(list)
    for row in rows:
        intervals[row["document_id"]].append((row[f"{field}_start"], row[f"{field}_end"]))
    return sum(len(texts[doc][start:end]) for doc, ranges in intervals.items()
               for start, end in merged(ranges))


def metrics(groups, texts, known):
    groups = [g for g in groups if g["key"] not in known]
    rows = [row for g in groups for row in g["occurrences"]]
    total = sum(map(len, texts.values()))
    compact = sum(len(g["occurrences"][0]["snippet"]) for g in groups)
    context = coverage(rows, texts, "context")
    clause = coverage(rows, texts, "clause")
    return {"article_count": len(texts), "source_characters": total,
            "candidate_groups": len(groups), "anchor_occurrences": len(rows),
            "compact_review_characters": compact,
            "compact_review_retained_pct": round(100 * compact / total, 2),
            "compact_review_reduction_pct": round(100 * (1 - compact / total), 2),
            "all_contexts_union_characters": context,
            "all_contexts_union_retained_pct": round(100 * context / total, 2),
            "all_contexts_union_reduction_pct": round(100 * (1 - context / total), 2),
            "full_clauses_union_characters": clause,
            "full_clauses_union_retained_pct": round(100 * clause / total, 2)}


def review_page(payload, texts=None):
    payload = {**payload, "reading_contexts": reading_contexts(payload, texts)}
    data = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    return '''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TSBP issue review</title>
<style>
*{box-sizing:border-box}body{font:16px/1.6 system-ui,sans-serif;max-width:1100px;margin:auto;padding:32px 24px;color:#243044;background:#f5f6f8}
h1{font-size:28px;margin:0}h2,h3,p{margin:0 0 12px}h2{font-size:20px}h3{font-size:21px}.muted{color:#626d7c;font-size:14px}.eyebrow{font-size:12px;font-weight:650;text-transform:uppercase;letter-spacing:.07em;color:#626d7c}
.cards,.toolbar,.match-actions{display:flex;flex-wrap:wrap;align-items:center;gap:12px}.cards{margin:20px 0}.card{background:white;border:1px solid #dce1e7;border-radius:8px;padding:10px 18px}.number{font-size:24px;font-weight:650}.toolbar{margin:16px 0}
input,textarea,select,button{font:inherit}input[type=text],input[type=number],textarea,select{border:1px solid #bfc8d2;border-radius:5px;padding:8px;width:100%}textarea{min-height:85px}button{padding:7px 12px;border:1px solid #bfc8d2;border-radius:5px;background:white;cursor:pointer}button:hover{background:#edf2f8}button:disabled{cursor:default}#search{margin:12px 0}input[type=checkbox]{accent-color:#216246}
.anchor-group{border:1px solid #d6dde5;border-radius:12px;background:white;margin:24px 0;overflow:hidden}.anchor-context{padding:22px 24px;background:#edf2f7;border-bottom:1px solid #d6dde5}.reading-context{font-size:19px;line-height:1.9;white-space:normal;overflow-wrap:anywhere}.match-card{padding:20px 24px;border-bottom:1px solid #e1e5ea}.match-card:last-child{border-bottom:0}.match-header{display:flex;align-items:start;justify-content:space-between;gap:16px}.match-actions{font-size:14px}.tag{font-size:12px;color:#526174;background:#edf2f7;border-radius:4px;padding:2px 6px}.known{background:#fafbfc;color:#626d7c}.approval-good{color:#167344}.card-folded{padding:8px 24px}.fold-row{display:flex;align-items:baseline;gap:14px;width:100%;border:0;background:none;padding:6px 0;font:inherit;color:inherit;text-align:left;cursor:pointer}.fold-name{font-size:17px;font-weight:600}.fold-button{margin-left:10px;padding:2px 8px;font-size:13px}.candidate-context{margin:10px 0;font-size:16px;white-space:pre-wrap}.note-controls{display:inline-flex;gap:6px;align-items:center}.note-controls textarea{min-width:220px}.note-controls button{padding:5px 8px}
mark{background:#ffdf89;border-radius:3px;padding:1px 0}a{color:#165ab0}details{margin:8px 0}summary{cursor:pointer;color:#315d87;font-size:14px;padding:6px 0}.handling-options{display:grid;grid-template-columns:1fr;gap:8px;margin:14px 0}.handling-panel{margin:0;border:1px solid #dce1e7;border-radius:7px;padding:8px 14px}.handling-panel>summary{font-size:15px;font-weight:600}.handling-panel label{display:block;margin:10px 0}.handling-panel input[type=text],.handling-panel textarea,.handling-panel select{display:block;margin-top:4px}.handling-panel .reading-alt,.approve-label{display:block}.approve-label{padding-top:12px;border-top:1px solid #e1e5ea;font-weight:600}.written-form-preview{background:#f3f7f5;border-radius:5px;padding:10px;margin:12px 0}.occurrence{padding:12px 0;border-top:1px solid #eee}.snippet{white-space:pre-wrap}.evidence{margin-top:12px}.mapping-status{color:#8c3225}.match-status{font-size:13px}.custom-save{margin:8px 0}
@media(max-width:640px){body{padding:20px 12px}.anchor-context,.match-card{padding:16px}.match-header{display:block}.match-actions{margin-bottom:12px}.cards{gap:8px}.card{padding:8px 12px}.reading-context{font-size:18px}}
</style>
<h1 id="title"></h1>
<p>Review matches around each original Roman-text segment. Read the shared passage, then choose how to handle each candidate word.</p>
<div class="cards" id="stats"></div>
<p class="muted">Candidates sharing a Roman-text segment appear together in article order, longest first. A word appearing in several passages shares one review decision. Approving one candidate does not approve the others.</p>
<div class="toolbar"><button id="export-review">Export review.json</button> <button id="load-review">Load review.json</button><input id="review-file" type="file" accept="application/json" hidden></div>
<p id="review-status" class="muted" role="status"></p>
<p id="screening-policy" class="muted"></p>
<details><summary>Extraction method and filters</summary>
<p class="muted" id="policy"></p>
<p class="muted" id="normalization"></p>
<p class="muted" id="moe-policy"></p>
<p class="muted" id="context-policy"></p>
<p class="muted" id="article-policy"></p>
</details>
<details id="ignored-settings"><summary>Edit ignored forms</summary>
<label for="known">Exact final anchors, comma or newline separated. Case is ignored; tones and hyphens stay distinct.</label>
<textarea id="known" placeholder="Add ignored forms after reviewing the batch"></textarea>
<button id="apply">Apply ignored forms</button> <button id="download">Download ignored forms</button>
</details>
<label><input id="showKnown" type="checkbox"> Show excluded rows</label>
<label id="excluded-filter-label" hidden>Show <select id="excluded-filter"><option value="segments" selected>Ignored segments only</option><option value="all">All rows, including excluded</option></select></label>
<p class="muted">Excluded rows include ignored matches and segments, tracked spellings, covered fragments, unrecognized forms and model rejections. Use Ignored segments only to find Restore segment.</p>
<input id="search" type="text" placeholder="Search an anchor, snippet, or article title">
<p class="muted" id="count"></p>
<nav class="toolbar" aria-label="Review pages"><button id="previous-page" type="button">Previous page</button><span id="section-page" class="muted" role="status"></span><button id="next-page" type="button">Next page</button></nav>
<main id="rows" aria-label="Matches grouped by Roman-text segment"></main>
<p class="muted">All processing is local. Every romanized span uses the same MOE lookup and anchoring process. Deduplication compares complete final spellings, including normalized TL spellings with Han characters preserved, against tracked preferred forms. Romanized components, inferred Han readings, MOE headwords, canonical readings and aliases do not trigger deduplication. Source files and lexicon entries were not modified.</p>
<script>
const data=PAYLOAD;
WRITTEN_FORM_SCRIPT
REVIEW_SCRIPT
</script></html>'''.replace("WRITTEN_FORM_SCRIPT", Path(__file__).with_name('written_forms.js').read_text()).replace("REVIEW_SCRIPT", Path(__file__).with_name('review.js').read_text()).replace("PAYLOAD", data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--known", type=Path)
    parser.add_argument("--exclude-contexts", type=Path, default=None,
                        help="Exact literal context phrases to ignore in every source document")
    parser.add_argument("--exclude-articles", type=Path, default=None,
                        help="JSON array of exact document IDs to omit from this issue")
    parser.add_argument("--check-articles", action="store_true",
                        help="Inspect issue articles for all-POJ/all-TL and Latin-heavy bodies without writing pilot files")
    parser.add_argument("--include-romanized-articles", action="store_true",
                        help="Retain automatically detected all-POJ/all-TL articles unless listed in --exclude-articles")
    parser.add_argument("--lexicon", type=Path, help="Read tracked preferred forms recursively from entries/")
    parser.add_argument("--mappings", type=Path, help="Shared whole-word source mappings (defaults to decisions/tsbp-source-mappings.json)")
    parser.add_argument("--normalization", type=Path, help="Output from normalize_anchors.mjs")
    parser.add_argument("--moe", action="store_true", help="Look up the pinned MOE dictionary and match mixed-form contexts")
    parser.add_argument("--radius", type=int, default=6)
    args = parser.parse_args()
    if not args.check_articles and args.out is None:
        parser.error("--out is required unless --check-articles is set")
    if args.moe and not (args.lexicon and args.normalization):
        raise ValueError("MOE lookup requires --lexicon and --normalization")
    if args.exclude_contexts is None and args.out is not None:
        args.exclude_contexts = args.out / 'excluded-contexts.json'
    if args.exclude_articles is None and args.out is not None:
        args.exclude_articles = args.out / 'excluded-articles.json'
    excluded_articles = (json.loads(args.exclude_articles.read_text())
                         if args.exclude_articles is not None and args.exclude_articles.exists() else [])
    if not isinstance(excluded_articles, list) or any(not isinstance(s, str) or not s for s in excluded_articles):
        raise ValueError('Article exclusions must be a JSON array of nonempty exact document IDs')
    content = args.corpus.read_bytes()
    tagged = [json.loads(line) for line in content.splitlines()
              if f'issue:{args.issue}'.encode() in line]
    tagged = [d for d in tagged if f"issue:{args.issue}" in d["metadata"]["tags"]]
    catalog = [d for d in tagged if CATALOG_TITLE.fullmatch(d["metadata"]["title"])]
    non_catalog = [d for d in tagged if d not in catalog]
    unknown = set(excluded_articles) - {d['id'] for d in non_catalog}
    if unknown:
        raise ValueError(f'Excluded article IDs not found in issue {args.issue}: {sorted(unknown)}')
    if args.check_articles:
        if not non_catalog:
            raise SystemExit("No articles found for this issue")
        print(json.dumps(inspect_issue_articles(non_catalog, catalog, args.issue, excluded_articles),
                         ensure_ascii=False, indent=2))
        return
    excluded_set = set(excluded_articles)
    omitted = [d for d in non_catalog if d['id'] in excluded_set]
    remaining = [d for d in non_catalog if d['id'] not in excluded_set]
    if args.include_romanized_articles:
        auto_omitted, docs = [], remaining
    else:
        auto_omitted, docs = [], []
        for doc in remaining:
            doc_metrics = romanized_article_metrics(doc["text"])
            if doc_metrics["all_romanized"]:
                auto_omitted.append((doc, doc_metrics))
            else:
                docs.append(doc)
    if not docs:
        raise SystemExit("No articles found for this issue")
    known = {key(s) for s in json.loads(args.known.read_text())} if args.known else set()
    excluded_contexts = json.loads(args.exclude_contexts.read_text()) if args.exclude_contexts.exists() else []
    if not isinstance(excluded_contexts, list) or any(not isinstance(s, str) or not s for s in excluded_contexts):
        raise ValueError('Context exclusions must be a JSON array of nonempty exact phrases')
    records, preferred = preferred_index(args.lexicon) if args.lexicon else ([], {})
    custom_resolutions = verified_custom_resolutions(
        args.out / 'handled-custom-requests.json', records, args.lexicon)
    normalization = json.loads(args.normalization.read_text()) if args.normalization else None
    normalized = {row["anchor"]: row for row in normalization["records"]} if normalization else {}
    persisted = read_settings(args.out, {'issue':args.issue, 'corpus_sha256':hashlib.sha256(content).hexdigest(),
                                         'corpus_path':str(args.corpus)})
    known.update(key(form) for form in persisted.get('ignored_forms', []))
    texts = {d["id"]: d["text"] for d in docs}
    groups = defaultdict(list)
    blocked_records, skipped_anchors = [], []
    for doc in docs:
        blocked = excluded_context_spans(doc['text'], excluded_contexts)
        blocked_records.extend({**row, 'document_id': doc['id'], 'url': doc['metadata']['original_url']} for row in blocked)
        rows = list(occurrences(doc, args.radius, excluded_contexts))
        retained_positions = {(row['anchor_start'], row['anchor_end']) for row in rows}
        if blocked:
            skipped_anchors.extend(row for row in occurrences(doc, args.radius)
                                   if (row['anchor_start'], row['anchor_end']) not in retained_positions)
        for row in rows:
            groups[row["key"]].append(row)
    grouped = [{"key": k, "display": rows[0]["anchor"], "occurrences": rows,
                "article_count": len({o["document_id"] for o in rows})}
               for k, rows in groups.items()]
    for group in grouped:
        # Prefer a representative with Han context, preserving corpus order on ties.
        group["occurrences"].sort(key=lambda row: -sum(han(c) for c in row["snippet"]))
    grouped.sort(key=lambda g: (-len(g["occurrences"]), g["key"]))
    baseline = metrics(grouped, texts, set())
    if normalization and set(normalized) != {g["key"] for g in grouped}:
        raise ValueError("Normalization input does not cover exactly the current anchors; rerun normalize_anchors.mjs")
    for group in grouped:
        source_key = group["key"]
        norm = normalized.get(source_key, {})
        group["normalized_tl"] = norm.get("normalized_tl")
        group["parser_compatible"] = norm.get("parseable")
        group["normalization_errors"] = norm.get("errors", [])
        group['preferred_matches'] = []
        group['exclusion_reason'] = None
    roman_grouped = grouped
    moe, moe_lookups = None, None
    covered_singles = []
    if args.moe:
        tracked_multi = {key(form) for record in records for form in record['multi_syllable_written_forms']}
        grouped, moe, moe_lookups = enrich(grouped, texts, args.lexicon, tracked_multi)
        covered_singles = moe.pop('covered_single_syllable_audit', [])
    curated, tracked, unparseable = apply_final_exclusions(grouped, known, preferred)
    mapping_path = args.mappings or ((args.lexicon / "decisions/tsbp-source-mappings.json") if args.lexicon else args.out / "source-mappings.json")
    mapping_rows = json.loads(mapping_path.read_text()) if mapping_path.exists() else []
    active_mappings, stale_mappings = verified_mappings(mapping_rows, records)
    apply_mappings(grouped, active_mappings)
    mapped = {g["key"] for g in grouped if g["source_mapping"]}
    effective = curated | tracked | unparseable | mapped
    def excluded_counts(forms):
        matches = [g for g in grouped if g["key"] in forms]
        return {"matched_groups": len(matches), "occurrences": sum(len(g["occurrences"]) for g in matches)}
    summary = {"issue": args.issue, "radius_base_characters": args.radius,
               "corpus_path": str(args.corpus.resolve()),
               "corpus_sha256": hashlib.sha256(content).hexdigest(),
               "excluded_catalog_ids": [d["id"] for d in catalog],
               "article_exclusions": {
                   "configuration": str(args.exclude_articles.resolve()),
                   "document_ids": sorted(set(excluded_articles)),
                   "articles": [{"id": d['id'], "title": d['metadata']['title'],
                                 "url": d['metadata']['original_url'], "characters": len(d['text'])}
                                for d in omitted]},
               "romanized_article_exclusions": {
                   "enabled": not args.include_romanized_articles,
                   "policy": {
                       "min_latin_chars": ROMANIZED_MIN_LATIN_CHARS,
                       "min_latin_ratio": ROMANIZED_MIN_LATIN_RATIO,
                       "min_toned_anchor_ratio": ROMANIZED_MIN_TONED_ANCHOR_RATIO,
                   },
                   "document_ids": [d["id"] for d, _ in auto_omitted],
                   "articles": [
                       {
                           "id": d["id"],
                           "title": d["metadata"]["title"],
                           "url": d["metadata"]["original_url"],
                           "characters": len(d["text"]),
                           "body_han_chars": m["body_han_chars"],
                           "body_latin_chars": m["body_latin_chars"],
                           "body_latin_ratio": m["body_latin_ratio"],
                           "toned_anchor_ratio": m["toned_anchor_ratio"],
                       }
                       for d, m in auto_omitted
                   ],
               },
               "known_forms": sorted(known), "baseline": baseline,
               "handled_custom_requests": custom_resolutions,
               "ignored_segments": persisted.get("ignored_segments", []),
               "segment_settings_sha256": persisted.get("settings_sha256"),
               "source_mappings": active_mappings, "stale_source_mappings": stale_mappings,
               "context_exclusions": {'phrases': excluded_contexts, 'source_matches': len(blocked_records),
                                      'skipped_anchor_occurrences': len(skipped_anchors),
                                      'matching': 'exact literal, case-sensitive; before extraction and MOE lookup',
                                      'configuration': str(args.exclude_contexts.resolve())},
               "tracked_preferred_forms": sorted(tracked),
               "unparseable_forms": sorted(unparseable),
               "normalization": {**normalization["converter"],
                                 "changed_groups": sum(g["normalized_tl"] is not None and g["normalized_tl"] != g["key"] for g in roman_grouped)} if normalization else None,
               "moe": moe, "dedup_stage": "after_moe_all_supported_anchors",
               "regrouped_baseline": metrics(grouped, texts, set()),
               "lexicon_root": str(args.lexicon.resolve()) if args.lexicon else None,
               "lexicon_entry_count": len(records), "lexicon_inventory": records,
               "exclusions": {"mapped_source_form": excluded_counts(mapped), "curated_form": {**excluded_counts(curated), "forms": sorted(known)},
                              "tracked_preferred_form": {**excluded_counts(tracked),
                                  "eligible_preferred_forms": len(preferred), "forms": sorted(tracked)},
                              "unparseable": {**excluded_counts(unparseable), "forms": sorted(unparseable)}},
               "curated_only": metrics(grouped, texts, curated),
               "filtered": metrics(grouped, texts, effective),
               "article_inventory": [{"id": d["id"], "title": d["metadata"]["title"],
                                      "url": d["metadata"]["original_url"],
                                      "characters": len(d["text"])} for d in docs]}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / 'covered-single-audit.json').write_text(json.dumps(covered_singles, ensure_ascii=False, indent=2) + '\n')
    (args.out / "context-exclusion-audit.json").write_text(json.dumps({'source_spans': blocked_records, 'skipped_anchors': skipped_anchors}, ensure_ascii=False, indent=2) + '\n')
    with (args.out / "occurrences.jsonl").open("w") as out:
        for group in grouped:
            for row in group["occurrences"]:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
    group_text = json.dumps(grouped, ensure_ascii=False, indent=2) + "\n"
    (args.out / "groups.json").write_text(group_text)
    summary["review_groups_sha256"] = hashlib.sha256(group_text.encode()).hexdigest()
    screening_path = args.out / 'machine-screen.json'
    if args.moe and screening_path.exists():
        report = read_screening(screening_path)
        grouped = apply_screening(grouped, report, args.issue, summary['corpus_sha256'],
                                  summary['review_groups_sha256'])
        rejected = {g['key'] for g in grouped if g['exclusion_reason'] == 'machine_rejected'}
        summary['machine_screening'] = {
            'sha256': screening_sha(screening_path), 'scope': report['scope'],
            'models': sorted({r['model'] for r in report['decisions']}),
            'occurrences': len(report['decisions']),
            'decision_counts': {d: sum(r['decision'] == d for r in report['decisions'])
                                for d in ('keep', 'hold', 'reject')},
            'fully_rejected_groups': len(rejected)}
        summary['exclusions']['machine_rejected'] = excluded_counts(rejected)
        summary['filtered'] = metrics(grouped, texts, effective | rejected)
    (args.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    (args.out / "roman-groups.json").write_text(json.dumps(roman_grouped, ensure_ascii=False, indent=2) + "\n")
    if moe_lookups is not None:
        (args.out / "moe-lookup.json").write_text(json.dumps(moe_lookups, ensure_ascii=False, indent=2) + "\n")
    exclusions = [{"anchor": g["key"], "reason": g["exclusion_reason"],
                   "occurrences": len(g["occurrences"]), "article_count": g["article_count"],
                   "preferred_matches": g["preferred_matches"], "source_mapping": g.get("source_mapping")}
                  for g in grouped if g["exclusion_reason"]]
    (args.out / "exclusions.json").write_text(json.dumps(exclusions, ensure_ascii=False, indent=2) + "\n")
    (args.out / "known-forms.json").write_text(json.dumps(sorted(known), ensure_ascii=False, indent=2) + "\n")
    (args.out / "review.html").write_text(review_page({**summary, "groups": grouped}, texts))
    print(json.dumps({k: summary[k] for k in ("issue", "romanized_article_exclusions", "known_forms", "exclusions", "moe", "baseline", "curated_only", "filtered")}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
