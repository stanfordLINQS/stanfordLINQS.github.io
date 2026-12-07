#!/usr/bin/env python3
"""Regenerate assets/js/publications-data.js from Amir Safavi-Naeini's publication record.

Usage:
    python scripts/update-publications.py            # fetch, enrich, write
    python scripts/update-publications.py --dry-run  # print what would change

OpenAlex (author A5067600960, linked to Amir's ORCID) decides which papers appear;
set OPENALEX_API_KEY to use a free key (https://openalex.org/settings/api). Each work is
kept only if it is a journal article (verified against Crossref) or an arXiv preprint
that has not been published yet. Conference abstracts, proceedings, corrections, and
cover-art entries are dropped. Patents are carried forward from the current list (no
free patent search allows scripts); add new ones under "patents" in the overrides.
Pending applications show only until a granted patent has the same title. Crossref and arXiv supply
full author lists, DOIs, volume/pages, and arXiv IDs. Equal-contribution authors
("contributed equally") are read from PubMed's equal-contribution flags (published
version), falling back to each paper's arXiv LaTeX source, and marked with an asterisk.

Hand fixes go in scripts/publications-overrides.json. Lookups are cached in
scripts/publications-cache.json so daily runs only query new entries.

On any fetch failure, or if the result looks truncated, the script exits non-zero
without writing.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from equal_contribution import equal_contributors, source_texts

OPENALEX_AUTHOR = "A5067600960"  # Amir H. Safavi-Naeini, ORCID 0000-0001-6176-1274
FIRST_YEAR = 2016
ARXIV_AUTHOR = "Safavi-Naeini"
CROSSREF_MAILTO = "linqs-website@stanford.edu"

ROOT = Path(__file__).resolve().parent.parent
DATA_JS = ROOT / "assets/js/publications-data.js"
CACHE = ROOT / "scripts/publications-cache.json"
OVERRIDES = ROOT / "scripts/publications-overrides.json"

API_UA = f"LINQS-website/1.0 (mailto:{CROSSREF_MAILTO})"

TITLE_MATCH = 0.9
# Titles often change a little between preprint and publication.
PREPRINT_MATCH = 0.82

SKIP_TITLE = re.compile(
    r"^(author|publisher)\s+correction|^correction\b|^erratum|^retraction"
    r"|publisher[’']s\s+note|\berratum\b"
    r"|^(inside\s+)?(front|back)\s+cover|^cover\s+picture|^frontispiece"
    r"|\([^()]*\b\d{1,2}/\d{4}\)\s*$"  # "... (Advanced Optical Materials 8/2026)"
    r"|\(vol\.? \d+, pg\.? \d+, \d{4}\)\s*$",  # erratum: "... (vol 58, pg 2235, 2019)"
    re.IGNORECASE,
)
CONFERENCE_JOURNAL = re.compile(r"web of conferences|proceedings|conference series", re.IGNORECASE)
ARXIV_ID = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}|[a-z\-]+/\d{7})|10\.48550/arxiv\.(\d{4}\.\d{4,5})", re.IGNORECASE)



# --------------------------------------------------------------------------- fetch


def get(url: str, ua: str, retries: int = 3) -> bytes:
    for attempt in range(retries):
        try:
            headers = {"User-Agent": ua}
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            if attempt == retries - 1:
                raise RuntimeError(f"{exc} ({url.split('?')[0]})") from exc
            time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable")


def fetch_openalex() -> list[dict]:
    works: list[dict] = []
    cursor = "*"
    while cursor:
        params = {
            "filter": f"authorships.author.id:{OPENALEX_AUTHOR},publication_year:>{FIRST_YEAR - 1}",
            "select": "id,doi,title,type,publication_year,publication_date,locations",
            "per-page": "200",
            "cursor": cursor,
            "mailto": CROSSREF_MAILTO,
        }
        if os.environ.get("OPENALEX_API_KEY"):
            params["api_key"] = os.environ["OPENALEX_API_KEY"]
        data = json.loads(get("https://api.openalex.org/works?" + urllib.parse.urlencode(params), API_UA))
        for w in data["results"]:
            doi = (w.get("doi") or "").removeprefix("https://doi.org/").lower()
            links = [doi] + [l.get(k) or "" for l in w.get("locations") or [] for k in ("landing_page_url", "pdf_url")]
            arxiv = next((m.group(1) or m.group(2) for m in map(ARXIV_ID.search, links) if m), None)
            works.append(
                {
                    "id": w["id"].rsplit("/", 1)[-1],
                    "title": clean(w.get("title") or ""),
                    "type": w.get("type") or "",
                    "year": w.get("publication_year"),
                    "date": w.get("publication_date") or "",
                    "doi": "" if doi.startswith("10.48550/") else doi,
                    "arxiv": arxiv,
                }
            )
        cursor = data["meta"].get("next_cursor")
    if len(works) < 50:
        raise RuntimeError(f"OpenAlex returned only {len(works)} works")
    return works


def previous_patents() -> list[dict]:
    """The patents already on the site. No free patent search allows scripts, so the list
    is carried forward and new patents are added by hand under "patents" in the overrides."""
    if not DATA_JS.exists():
        return []
    entries = json.loads(DATA_JS.read_text().split("window.PUBLICATIONS = ", 1)[1].rstrip().rstrip(";"))
    return [e for e in entries if e.get("patent")]


def fetch_arxiv() -> list[dict]:
    query = urllib.parse.urlencode(
        {"search_query": f'au:"{ARXIV_AUTHOR}"', "max_results": "2000", "sortBy": "submittedDate"}
    )
    root = ET.fromstring(get("https://export.arxiv.org/api/query?" + query, API_UA))
    ns = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
    papers = []
    for entry in root.findall("a:entry", ns):
        abs_id = entry.findtext("a:id", "", ns).rsplit("/abs/", 1)[-1]
        papers.append(
            {
                "arxiv": re.sub(r"v\d+$", "", abs_id),
                "title": clean(entry.findtext("a:title", "", ns)),
                "authors": [clean(a.findtext("a:name", "", ns)) for a in entry.findall("a:author", ns)],
                "doi": (entry.findtext("x:doi", "", ns) or "").strip().lower(),
                "year": int(entry.findtext("a:published", "0", ns)[:4]),
                "date": entry.findtext("a:published", "", ns)[:10],
            }
        )
    if not papers:
        raise RuntimeError("arXiv returned no papers")
    return papers


CROSSREF_FIELDS = (
    "DOI,title,type,author,container-title,volume,issue,page,article-number"
)


def crossref_doi(doi: str) -> dict | None:
    try:
        data = json.loads(get("https://api.crossref.org/works/" + urllib.parse.quote(doi), API_UA))
    except Exception:  # noqa: BLE001
        return None
    # Keep only the fields the script uses; full records carry long reference lists.
    return {k: v for k, v in data["message"].items() if k in CROSSREF_FIELDS.split(",")}


# ------------------------------------------------------------------------- helpers


def clean(text: str) -> str:
    # Some sources draw math in titles as inline SVG; keep its text label.
    text = re.sub(r'<svg[^>]*aria-label="([^"]*)".*?</svg>', r"\1", text or "", flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def norm(title: str) -> str:
    title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


def initials(given: str) -> str:
    out = []
    for word in given.replace(".", ". ").split():
        parts = [p for p in word.split("-") if p]
        if parts:
            out.append("".join(p[0].upper() + "." for p in parts))
    return "".join(out)


def tidy_family(family: str) -> str:
    return family.title() if family.isupper() and len(family) > 2 else family


def crossref_authors(item: dict) -> str:
    names = []
    for a in item.get("author", []):
        if a.get("family"):
            given = initials(a.get("given", ""))
            names.append(f"{given} {tidy_family(a['family'])}".strip())
        elif a.get("name"):
            names.append(a["name"])
    return ", ".join(names)


NAME_PARTICLES = {"van", "von", "de", "der", "den", "del", "della", "da", "di", "du", "le", "la", "op", "ten", "ter"}


def full_name_authors(names: list[str]) -> str:
    out = []
    for name in names:
        parts = name.split()
        split = len(parts) - 1
        while split > 1 and parts[split - 1].lower() in NAME_PARTICLES:
            split -= 1  # "Raphaël Van Laer" -> family "Van Laer"
        family = " ".join(tidy_family(p) for p in parts[split:])
        out.append(f"{initials(' '.join(parts[:split]))} {family}".strip() if parts else name)
    return ", ".join(out)


def journal_entry(item: dict, year: int) -> dict:
    entry = {
        "year": year,
        "authors": crossref_authors(item),
        "title": clean((item.get("title") or [""])[0]),
        "journal": clean((item.get("container-title") or [""])[0]),
    }
    if item.get("volume"):
        entry["volume"] = item["volume"]
    if item.get("issue"):
        entry["issue"] = item["issue"]
    pages = item.get("page") or item.get("article-number")
    if pages:
        entry["pages"] = pages.replace("-", "–")
    entry["yearLabel"] = year
    entry["doi"] = item["DOI"].lower()
    return entry


def is_journal_article(item: dict | None) -> bool:
    return bool(
        item
        and item.get("type") == "journal-article"
        and item.get("container-title")
        and not CONFERENCE_JOURNAL.search(item["container-title"][0])
        and "supplement" not in (item.get("issue") or "").lower()  # meeting-abstract supplements
        and not SKIP_TITLE.search(clean((item.get("title") or [""])[0]))
    )


# --------------------------------------------------------------------------- build


def build(
    works: list[dict], arxiv: list[dict], patents: list[dict], cache: dict, overrides: dict
) -> tuple[list[dict], list[str]]:
    excluded = {norm(t) for t in overrides.get("exclude", [])}
    arxiv_by_id = {p["arxiv"]: p for p in arxiv}
    arxiv_by_doi = {p["doi"]: p for p in arxiv if p["doi"]}

    journals: dict[str, dict] = {}  # doi -> entry
    preprints: dict[str, dict] = {}  # arxiv id -> entry
    dropped: list[str] = []

    for work in works:
        if not work["year"] or work["year"] < FIRST_YEAR:
            continue
        if norm(work["title"]) in excluded or SKIP_TITLE.search(work["title"]):
            dropped.append(f"skip     {work['title']}")
            continue

        item = cache_doi(work["doi"], cache) if work["doi"] else None
        if is_journal_article(item):
            entry = journals.setdefault(item["DOI"].lower(), {**journal_entry(item, work["year"]), "_date": work["date"]})
            if work["arxiv"] and "arxiv" not in entry:
                entry["arxiv"] = work["arxiv"]
            continue

        paper = arxiv_by_id.get(work["arxiv"]) if work["arxiv"] else None
        if not paper:
            dropped.append(f"not-jrnl {work['title']} [{work['type']}, {work['doi'] or work['arxiv'] or work['id']}]")
            continue
        # A preprint whose arXiv record points at the published DOI becomes that article.
        item = cache_doi(paper["doi"], cache) if paper["doi"] else published_version(paper, cache)
        if is_journal_article(item):
            journals.setdefault(
                item["DOI"].lower(), {**journal_entry(item, work["year"]), "arxiv": paper["arxiv"], "_date": work["date"]}
            )
        else:
            preprints.setdefault(
                paper["arxiv"],
                {
                    "year": paper["year"],
                    "authors": full_name_authors(paper["authors"]),
                    "title": paper["title"],
                    "journal": "arXiv",
                    "arxiv": paper["arxiv"],
                    "yearLabel": paper["year"],
                    "_date": paper["date"],
                },
            )

    # Attach arXiv links to journal articles, and drop preprints that were published.
    for doi, entry in journals.items():
        paper = arxiv_by_id.get(entry.get("arxiv")) or arxiv_by_doi.get(doi) or best_arxiv_match(entry, arxiv)
        if paper:
            entry["arxiv"] = paper["arxiv"]
            if paper["arxiv"] in preprints:
                dropped.append(f"merged   {preprints.pop(paper['arxiv'])['title']}")
    for arxiv_id, pre in list(preprints.items()):
        if any(similar(pre["title"], j["title"]) >= PREPRINT_MATCH and same_first_author(pre, j) for j in journals.values()):
            dropped.append(f"merged   {preprints.pop(arxiv_id)['title']}")

    patents, more = patent_entries(patents + overrides.get("patents", []), excluded)
    dropped += more

    entries = list(journals.values()) + list(preprints.values()) + patents
    for entry in entries:
        if not entry.get("patent"):
            mark_equal_contribution(entry, cache)
    apply_edits(entries, overrides.get("edit", {}))
    entries.sort(key=lambda e: (int(e["year"]), e.pop("_date")), reverse=True)
    return entries, dropped


def patent_entries(entries: list[dict], excluded: set[str]) -> tuple[list[dict], list[str]]:
    """Granted patents, plus applications that no granted patent with the same title covers.

    Repeat filings (continuations) of one application show once (newest).
    """
    granted, applications, dropped = [], [], []
    # The list is carried forward, so a patent added in the overrides is also in the old
    # list after the first run; keep one copy of each number (the overrides one, listed last).
    entries = list({(e["journal"], e["patent"]): e for e in entries}.values())
    for entry in entries:
        if norm(entry["title"]) in excluded:
            continue
        entry = {**entry, "_date": str(entry["year"])}
        (applications if entry["journal"].endswith("App.") else granted).append(entry)
    out = list(granted)
    for app in sorted(applications, key=lambda e: -int(e["year"])):
        if any(similar(app["title"], p["title"]) >= TITLE_MATCH for p in granted):
            dropped.append(f"granted  {app['title']}")
        elif any(norm(app["title"]) == norm(p["title"]) for p in out if p["journal"] == app["journal"]):
            dropped.append(f"repeat   {app['title']}")
        else:
            out.append(app)
    return out, dropped


PUBLISHED_RECHECK_DAYS = 30


def published_version(paper: dict, cache: dict) -> dict | None:
    """The journal version of an arXiv preprint whose arXiv record has no DOI.

    OpenAlex sometimes credits Amir only with the preprint record of a published paper,
    so search Crossref by title. Misses are rechecked monthly while the preprint is recent.
    """
    key = f"pubof|{paper['arxiv']}"
    today = datetime.date.today()
    hit = cache.get(key)
    if hit and (
        hit["item"] or paper["year"] < today.year - 3
        or (today - datetime.date.fromisoformat(hit["checked"])).days < PUBLISHED_RECHECK_DAYS
    ):
        return hit["item"]
    params = {"query.title": paper["title"], "query.author": ARXIV_AUTHOR, "rows": "5",
              "select": CROSSREF_FIELDS, "mailto": CROSSREF_MAILTO}
    items = json.loads(get("https://api.crossref.org/works?" + urllib.parse.urlencode(params), API_UA))["message"]["items"]
    first = first_family(full_name_authors(paper["authors"]))
    match = next(
        (i for i in items if is_journal_article(i) and similar(paper["title"], (i.get("title") or [""])[0]) >= PREPRINT_MATCH
         and first_family(crossref_authors(i)) == first),
        None,
    )
    cache[key] = {"item": match, "checked": today.isoformat()}
    time.sleep(0.2)
    return match


def cache_doi(doi: str, cache: dict) -> dict | None:
    key = f"doi|{doi}"
    if key not in cache:
        cache[key] = crossref_doi(doi)
        time.sleep(0.2)
    return cache[key]


def first_family(authors: str) -> str:
    first = authors.split(",")[0].strip()
    return norm(first.split()[-1]) if first else ""


def same_first_author(a: dict, b: dict) -> bool:
    return first_family(a["authors"]) == first_family(b["authors"])


def best_arxiv_match(entry: dict, arxiv: list[dict]) -> dict | None:
    best, best_score = None, PREPRINT_MATCH
    for paper in arxiv:
        if abs(paper["year"] - int(entry["year"])) > 3:
            continue
        score = similar(entry["title"], paper["title"])
        if score >= best_score and first_family(entry["authors"]) == first_family(full_name_authors(paper["authors"])):
            best, best_score = paper, score
    return best


def family(name: str) -> str:
    """'D.J. Dean' -> 'dean'; 'R. Van Laer' -> 'vanlaer'."""
    first, _, rest = name.partition(" ")
    return norm(rest if first.endswith(".") and rest else name)


EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
PUBMED_RECHECK_DAYS = 30


def pubmed_equal(doi: str) -> dict:
    """Authors PubMed flags EqualContrib="Y" for this DOI ({"found": False} if not indexed)."""
    ident = {"tool": "linqs-website", "email": CROSSREF_MAILTO}
    query = urllib.parse.urlencode({"db": "pubmed", "term": f"{doi}[doi]", "retmode": "json", **ident})
    ids = json.loads(get(EUTILS + "esearch.fcgi?" + query, API_UA))["esearchresult"]["idlist"]
    if len(ids) != 1:
        return {"found": False, "names": []}
    time.sleep(0.4)
    query = urllib.parse.urlencode({"db": "pubmed", "id": ids[0], "retmode": "xml", **ident})
    root = ET.fromstring(get(EUTILS + "efetch.fcgi?" + query, API_UA))
    names = [
        f"{a.findtext('ForeName', '')} {a.findtext('LastName', '')}".strip()
        for a in root.iter("Author")
        if a.get("EqualContrib") == "Y" and a.findtext("LastName")
    ]
    return {"found": True, "names": names}


def equal_names(entry: dict, cache: dict) -> list[str]:
    """Equal-contribution names from PubMed if it has them, else from the arXiv source.

    Results are cached; old arXiv sources don't change, so each is downloaded once.
    PubMed can index a paper weeks after publication, so recent misses are rechecked.
    """
    today = datetime.date.today()
    if entry.get("doi"):
        key = f"pubmed|{entry['doi']}"
        hit = cache.get(key)
        stale = (
            hit is not None
            and not hit["found"]
            and int(entry["year"]) >= today.year - 1
            and (today - datetime.date.fromisoformat(hit["checked"])).days >= PUBMED_RECHECK_DAYS
        )
        if hit is None or stale:
            try:
                cache[key] = {**pubmed_equal(entry["doi"]), "checked": today.isoformat()}
                time.sleep(0.4)
            except Exception as exc:  # noqa: BLE001
                print(f"warning: PubMed lookup failed for {entry['doi']}: {exc}", file=sys.stderr)
        if cache.get(key, {}).get("names"):
            return cache[key]["names"]

    if entry.get("arxiv"):
        key = f"equal|{entry['arxiv']}"
        if key not in cache:
            try:
                blob = get(f"https://arxiv.org/e-print/{entry['arxiv']}", API_UA)
            except Exception as exc:  # noqa: BLE001
                print(f"warning: no arXiv source for {entry['arxiv']}: {exc}", file=sys.stderr)
                return []  # not cached, so the next run retries
            cache[key] = equal_contributors(source_texts(blob))
            time.sleep(3)
        return cache[key]
    return []


def mark_equal_contribution(entry: dict, cache: dict) -> None:
    """Flag equal contributors, regardless of their position in the author list."""
    authors = entry["authors"].split(", ")
    matched = set()
    for name in equal_names(entry, cache):
        formatted = full_name_authors([name])
        same = [a for a in authors if family(a) == family(formatted)]
        if len(same) > 1:
            same = [a for a in same if a[:1] == formatted[:1]]
        if len(same) == 1:
            matched.add(same[0])
    if len(matched) >= 2:
        entry["equalContribution"] = [a for a in authors if a in matched]


def apply_edits(entries: list[dict], edits: dict) -> None:
    by_title = {norm(e["title"]): e for e in entries}
    for title, fields in edits.items():
        entry = by_title.get(norm(title))
        if entry is None:
            print(f"warning: override for unknown title: {title}", file=sys.stderr)
            continue
        entry.update(fields)


# --------------------------------------------------------------------------- write

HEADER = """/**
 * Lab publications (Amir Safavi-Naeini), generated from OpenAlex, Crossref, arXiv, and
 * Google Patents by scripts/update-publications.py. Do not edit by hand: put fixes in
 * scripts/publications-overrides.json and rerun the script.
 */
window.PUBLICATIONS = """


def render(entries: list[dict]) -> str:
    return HEADER + json.dumps(entries, indent=2, ensure_ascii=False) + ";\n"


CACHE_KINDS = {"doi", "pubmed", "equal", "pubof"}


def previous_count() -> int:
    if not DATA_JS.exists():
        return 0
    return len(re.findall(r'^\s*"?title"?:', DATA_JS.read_text(), flags=re.MULTILINE))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Print the result without writing files")
    parser.add_argument("--verbose", action="store_true", help="List every dropped OpenAlex work and patent")
    args = parser.parse_args()

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    overrides = json.loads(OVERRIDES.read_text()) if OVERRIDES.exists() else {}

    try:
        works = fetch_openalex()
        arxiv = fetch_arxiv()
        patents = previous_patents()
        entries, dropped = build(works, arxiv, patents, cache, overrides)
    except Exception as exc:  # noqa: BLE001
        print(f"Update failed, leaving publications unchanged: {exc}", file=sys.stderr)
        return 1

    before = previous_count()
    print(f"OpenAlex works: {len(works)}; patents: {len(patents)}; published: {len(entries)} (was {before}); dropped: {len(dropped)}")
    if args.verbose:
        print("\n".join(sorted(dropped)))
    if before >= 50 and len(entries) < 0.8 * before:
        print("Result is much smaller than the current list; refusing to overwrite.", file=sys.stderr)
        return 1

    if args.dry_run:
        print(render(entries))
        return 0
    DATA_JS.write_text(render(entries))
    # Drop entries left over from the old Google Scholar lookups.
    cache = {k: v for k, v in cache.items() if k.split("|", 1)[0] in CACHE_KINDS}
    CACHE.write_text(json.dumps(cache, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
