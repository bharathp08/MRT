# End-to-End Project Process and Code Idea

This document explains the full scraping process in this workspace from start to finish.
It includes:
- the original baseline approach,
- all major crawler versions,
- data flow,
- link extraction logic,
- JS fallback logic,
- parallelization,
- error handling,
- output structure,
- and practical run commands.

The goal is to keep every step explicit so no process is skipped.

---

## 1) Project Goal

Given an input CSV of master URLs (blog/resource/insight landing pages), crawl:
1. each master page,
2. then inner/detail links from that page,
3. then write grouped output rows in CSV as:
   - `N` for master,
   - `N.1` ... `N.k` for child pages,
   - plus configurable blank separator rows between groups.

Also support:
- JS-heavy websites,
- unreachable/slow sites,
- resume/progress behavior where needed,
- and robust filtering so links are useful detail pages instead of nav/footer noise.

---

## 2) Workspace Inputs and Outputs

### Inputs
- `competitors_Sheet2.csv` (seed/master URLs)

### Outputs (historical and final)
- `scraped_pages2.csv` (from `scrp.py` flow)
- `scraped_crawl_output_final.csv` (from `scrp_crawl.py` flow)
- `scraped_crawl_output2_final.csv` (from `scrp_crawl2.py` parallel flow)

### Progress File (for `scrp.py`)
- `scraped_pages_progress.json`

---

## 3) Evolution of the Implementation

The project evolved in three major phases:

1. **Phase A - Botasaurus flow (`scrp.py`)**
   - Master+detail scraping with progress tracking.
   - Focus on safe continuation and filtering.

2. **Phase B - Scrapy flow (`scrp_crawl.py`)**
   - Structured crawler with grouped IDs and 5 blank rows between groups.
   - Added Playwright fallback for JS-heavy pages.

3. **Phase C - Parallel resilient flow (`scrp_crawl2.py`)**
   - Master pages run in parallel.
   - Child pages run in parallel per master.
   - Added stronger script/JSON URL discovery and better hub/self-link suppression.

---

## 4) Phase A Details - `scrp.py`

### 4.1 Purpose
`scrp.py` is a Botasaurus/Driver-based master+detail scraper with resumable progress.

### 4.2 Core Pipeline
1. Read `competitors_Sheet2.csv`.
2. Auto-detect URL column (`url`, `website`, `link`, etc.).
3. Normalize URLs.
4. Load progress state from `scraped_pages_progress.json`.
5. Collect already-saved URLs from output CSV (dedupe safety).
6. For each unprocessed master URL:
   - open page,
   - discover candidate links,
   - score/filter links,
   - scrape content from child pages (or master page if no child links),
   - append new rows,
   - update progress.

### 4.3 Filtering Logic
Candidate links are evaluated with rules such as:
- reject `javascript:`, `mailto:`, `tel:`
- keep same-domain links
- down-rank category/tag/search/legal pages
- up-rank article-like paths (`/blog/`, `/insight`, `/news`, date paths)
- support anchor text cues (`read more`, `view post`, etc.)

### 4.4 Content Extraction
Page text strategy:
- try article/main paragraphs first
- fallback to body text
- normalize whitespace
- truncate by max chars

### 4.5 Progress Safety
- stores `processed_master_urls`
- stores `processed_page_urls`
- supports stale-progress auto-fix when output is missing but progress says done

### 4.6 Code Idea (Pseudo)
```text
for master_url in remaining_masters:
    page_rows = scrape_master_and_detail_pages(master_url)
    unique_rows = [row for row in page_rows if row.url not in processed_page_urls]
    append_to_csv(unique_rows)
    mark_master_done(master_url)
    save_progress()
```

---

## 5) Phase B Details - `scrp_crawl.py`

### 5.1 Purpose
`scrp_crawl.py` formalizes the crawl using Scrapy and enforces grouped output format.

### 5.2 Spider Design
Class: `MasterInnerCrawler`

Flow:
1. `start_requests()` emits one request per master URL.
2. `parse_master()`:
   - extract master content,
   - extract and rank inner links,
   - optionally run JS fallback,
   - emit child requests.
3. `parse_inner()`:
   - extract child content,
   - optionally run JS fallback.
4. `on_master_error()` / `on_inner_error()`:
   - still emit rows with blank content for traceability.

### 5.3 JS Fallback
- Uses Playwright async API in a worker thread.
- Avoids event loop conflicts by creating a Windows-safe loop.
- Fallback triggers when content is too short or link count is too low.

### 5.4 Grouped Output Format
After crawl completion:
- rows grouped by master index
- IDs look like `1`, `1.1`, `1.2`, ...
- exactly N blank rows inserted between groups (`--blank-rows`, default 5)

### 5.5 Code Idea (Pseudo)
```text
for master in master_urls:
    add_row(id=group_index, url=master, content=master_content)
    for child in top_scored_children[:max_inner_links]:
        add_row(id=f"{group_index}.{child_idx}", url=child, content=child_content)

final_records = flatten_with_blank_separators(rows_by_group)
write_csv(final_records)
```

---

## 6) Phase C Details - `scrp_crawl2.py` (Current Parallel Version)

### 6.1 Why this version exists
To handle:
- slow/unreachable sites without blocking all work,
- high total runtime from sequential crawling,
- JS-heavy masters where static HTML misses detail links,
- master pages (example Mercer) that were producing empty/weak child results.

### 6.2 High-Level Architecture
`ThreadPoolExecutor` at two levels:
1. **Master-level parallelism** (`--max-master-workers`)
2. **Child-level parallelism per master** (`--max-child-workers`)

Main steps:
1. Read and normalize master URLs.
2. Submit each master to parallel executor.
3. In each master task:
   - fetch static HTML (`requests` + timeout/retry),
   - extract content and inner links,
   - optional JS fallback for content/links,
   - create master row,
   - crawl selected child links in parallel,
   - return group rows.
4. Merge all groups by master index.
5. Flatten groups with blank separators.
6. Write final CSV.

### 6.3 HTTP Robustness
`safe_get()` includes:
- request timeout (`--timeout-seconds`)
- retry count (`--retries`)
- debug logs per attempt

This isolates failing hosts so other masters continue.

### 6.4 JS Rendering Path
`render_with_playwright()`:
- sync Playwright API
- guarded by lock for safer browser startup on Windows
- returns rendered URL + HTML

Fallback conditions:
- low content length (`--min-content-chars`)
- low inner-link count (`--js-min-inner-links`)

### 6.5 Link Discovery (Important)
`scrp_crawl2.py` uses multiple sources:
1. Normal `<a href>` extraction
2. `ld+json` script parsing (`url`, `@id`, `mainEntityOfPage`)
3. Escaped URL patterns from hydration script blocks
4. Relative `"url":"/path"` patterns in embedded JSON

Then scoring/filtering is applied.

### 6.6 Link Scoring and Suppression
Rules include:
- reject `javascript/mailto/tel`
- keep same-domain URLs
- skip self-link (same as master)
- boost likely article pages (`/blog`, `/article`, `/insight`, `/news`, date paths)
- penalize hub/index pages (`/insights`, `/resources`, `/blog`, `/newsroom`, etc.)
- penalize legal/noise pages (`privacy`, `terms`, `contact`, etc.)

### 6.7 Content Extraction
For any page:
1. article text
2. main text
3. body fallback

Also removes common hydration/noise patterns.

### 6.8 Group Output Contract
- Master row: `link_id = N`
- Child rows: `N.1 ... N.k`
- Blank separators: configurable count between groups

This contract matches the requested output design.

### 6.9 Code Idea (Pseudo)
```text
master_futures = submit(process_master(idx, url)) in parallel

for each completed master_future:
    rows_by_group[idx] = rows

records = flatten_rows_for_csv(rows_by_group, blank_rows)
write_output_csv(records)
```

`process_master()` pseudo:
```text
final_url, html = safe_get(master_url)
master_content = extract_content(html)
links = extract_inner_links(html)

if js_fallback_needed:
    js_html = render_with_playwright(master_url)
    improve(master_content, links)

emit master row
emit child rows by scraping links in parallel
return rows
```

---

## 7) Mercer Example (Why it improved)

Problem observed earlier:
- Mercer master pages showed weak or empty child outputs.

Fixes applied in current flow:
1. JS fallback for low-link masters.
2. Structured-data URL extraction from scripts.
3. Self-link skip to avoid `N.1` repeating master URL.
4. Hub/index penalties to promote deeper detail pages.

Result:
- Mercer now produces populated child rows in grouped output.

---

## 8) CLI Controls (Current)

Main arguments in `scrp_crawl2.py`:
- `--input-csv`
- `--output-csv`
- `--max-master-urls`
- `--max-inner-links`
- `--blank-rows`
- `--max-master-workers`
- `--max-child-workers`
- `--timeout-seconds`
- `--retries`
- `--min-content-chars`
- `--js-fallback`
- `--js-min-inner-links`
- `--js-timeout-seconds`
- `--debug`

Example full run:
```powershell
& "c:/MRT Automation/.venv/Scripts/python.exe" "c:/MRT Automation/scrp_crawl2.py" `
  --input-csv "c:/MRT Automation/competitors_Sheet2.csv" `
  --output-csv "c:/MRT Automation/scraped_crawl_output2_final.csv" `
  --max-inner-links 15 `
  --blank-rows 5 `
  --max-master-workers 8 `
  --max-child-workers 6 `
  --timeout-seconds 18 `
  --retries 1 `
  --js-fallback `
  --js-min-inner-links 5 `
  --js-timeout-seconds 25
```

---

## 9) Error and Edge-Case Strategy

### 9.1 Unreachable or blocked sites
- Timeouts and retries are bounded.
- Failures do not stop other masters.
- Group still emits master row (possibly empty content) when needed.

### 9.2 Duplicate URLs
- Link-level dedupe per master.
- Output-level dedupe by `link_id` before writing.

### 9.3 JS-heavy sites
- Static first (fast path).
- Playwright fallback only when quality thresholds fail.

### 9.4 No inner links found
- Master row still emitted.
- Crawl remains structurally valid.

---

## 10) Data Quality Philosophy

The implementation prioritizes this order:
1. **Coverage** - do not lose groups due to one failing domain.
2. **Structure correctness** - grouped IDs and blank separators always consistent.
3. **Relevant child links** - detail pages over nav/hub/legal pages.
4. **Text quality** - clean extracted content while suppressing script noise.
5. **Performance** - parallel execution and bounded waits.

---

## 11) File-by-File Summary

- `scrp.py`
  - Botasaurus-based scraping with progress tracking.
  - Useful for resumable master/detail extraction.

- `scrp_crawl.py`
  - Scrapy-based grouped crawler with JS fallback and grouped output contract.

- `scrp_crawl2.py`
  - Parallel resilient crawler (master + child parallelism).
  - Stronger link extraction and robust failure isolation.

---

## 12) Final End-to-End Flow (Single View)

```text
Input CSV -> Detect URL column -> Normalize master URLs
    -> For each master (parallel):
        -> Static GET (timeout/retry)
        -> Extract master content
        -> Discover and score inner links (anchors + script/json)
        -> Optional JS fallback to improve links/content
        -> Emit master row N
        -> Crawl child links in parallel
        -> Emit rows N.1..N.k
    -> Merge all groups
    -> Sort rows inside each group
    -> Insert blank separators between groups
    -> Write final CSV
```

That is the complete process from start to end with all major logic paths included.
