import argparse
import concurrent.futures
import csv
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

import pandas as pd
import requests
from parsel import Selector

try:
	from playwright.sync_api import sync_playwright

	PLAYWRIGHT_AVAILABLE = True
except Exception:
	PLAYWRIGHT_AVAILABLE = False


DEFAULT_INPUT_CSV = r"C:\MRT Automation\competitors_Sheet2.csv"
DEFAULT_OUTPUT_CSV = r"C:\MRT Automation\scraped_crawl_output2.csv"


@dataclass
class ScrapedRow:
	group_index: int
	row_order: int
	link_id: str
	url: str
	scraped_data: str


def normalize_text(text: Optional[str]) -> str:
	if not text:
		return ""
	return re.sub(r"\s+", " ", str(text)).strip()


def normalize_url(url: str) -> str:
	value = normalize_text(url)
	if not value:
		return ""
	if value.startswith("//"):
		return "https:" + value
	if not value.startswith(("http://", "https://")):
		return "https://" + value
	return value


def strip_fragment(url: str) -> str:
	parsed = urlparse(url)
	return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))


def get_domain_key(url: str) -> str:
	host = (urlparse(url).netloc or "").lower().split(":")[0]
	if host.startswith("www."):
		host = host[4:]
	parts = [p for p in host.split(".") if p]
	if len(parts) >= 2:
		return ".".join(parts[-2:])
	return host


def detect_url_column(df: pd.DataFrame) -> str:
	preferred_names = [
		"url",
		"website",
		"link",
		"domain",
		"cleaned_b2b website",
		"cb_domain_url",
	]

	columns_lower = {c.lower(): c for c in df.columns}
	for name in preferred_names:
		if name in columns_lower:
			return columns_lower[name]

	for col in df.columns:
		sample = df[col].dropna().astype(str).head(30).tolist()
		if any(v.startswith("http://") or v.startswith("https://") for v in sample):
			return col

	return df.columns[0]


def read_master_urls(input_csv: str, max_master_urls: int) -> List[str]:
	if not os.path.exists(input_csv):
		raise FileNotFoundError(f"Input CSV not found: {input_csv}")

	df = pd.read_csv(input_csv)
	if df.empty:
		return []

	url_col = detect_url_column(df)
	urls = [normalize_url(u) for u in df[url_col].dropna().astype(str).tolist()]
	urls = [u for u in urls if u]

	if max_master_urls > 0:
		urls = urls[:max_master_urls]

	return urls


def safe_get(url: str, timeout_seconds: int, retries: int, debug: bool) -> Tuple[str, str]:
	headers = {
		"User-Agent": (
			"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
			"(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
		)
	}

	last_error = ""
	for attempt in range(retries + 1):
		try:
			response = requests.get(url, timeout=timeout_seconds, headers=headers, allow_redirects=True)
			response.raise_for_status()
			return response.url or url, response.text or ""
		except Exception as exc:
			last_error = str(exc)
			if debug:
				print(f"[debug] GET failed ({attempt + 1}/{retries + 1}) for {url}: {last_error}")
			if attempt < retries:
				time.sleep(min(2, 0.5 * (attempt + 1)))

	return url, ""


_playwright_lock = threading.Lock()


def render_with_playwright(url: str, timeout_seconds: int, debug: bool) -> Tuple[str, str]:
	if not PLAYWRIGHT_AVAILABLE:
		return url, ""

	timeout_ms = max(5, timeout_seconds) * 1000
	try:
		# Playwright browser startup is heavy; lock startup path to keep it stable on Windows.
		with _playwright_lock:
			with sync_playwright() as pw:
				browser = pw.chromium.launch(headless=True)
				page = browser.new_page()
				page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
				page.wait_for_timeout(1200)
				html = page.content() or ""
				final_url = page.url or url
				browser.close()
				return final_url, html
	except Exception as exc:
		if debug:
			print(f"[debug] Playwright render failed for {url}: {exc}")
		return url, ""


def clean_text_blocks(values: Iterable[str]) -> str:
	cleaned = [normalize_text(v) for v in values if normalize_text(v)]
	text = " ".join(cleaned)
	text = re.sub(r"(window\.___|self\.__next_f|webpack|__NEXT_DATA__)[^\n\r]*", " ", text, flags=re.IGNORECASE)
	text = re.sub(r"\s+", " ", text).strip()
	return text[:20000]


def extract_content(selector: Selector) -> str:
	article_text = selector.xpath(
		"//article//*[not(self::script or self::style or self::noscript or self::template)]/text()"
	).getall()
	if article_text:
		text = clean_text_blocks(article_text)
		if len(text) >= 120:
			return text

	main_text = selector.xpath(
		"//main//*[not(self::script or self::style or self::noscript or self::template)]/text()"
	).getall()
	if main_text:
		text = clean_text_blocks(main_text)
		if len(text) >= 120:
			return text

	body_text = selector.xpath(
		"//body//*[not(self::script or self::style or self::noscript or self::template)]/text()"
	).getall()
	return clean_text_blocks(body_text)


def score_candidate_link(base_url: str, href: str, anchor_text: str, in_layout_chrome: bool) -> int:
	href_l = href.lower()
	text_l = anchor_text.lower()
	parsed_href = urlparse(href)
	path_parts = [p for p in parsed_href.path.split("/") if p]

	if any(prefix in href_l for prefix in ["javascript:", "mailto:", "tel:"]):
		return -999

	score = 0

	if in_layout_chrome:
		score -= 3

	if any(k in text_l for k in ["read more", "continue", "view post", "full story", "read article"]):
		score += 6

	if any(k in href_l for k in ["/blog/", "/post", "/article", "/insight", "/news/", "/resource/"]):
		score += 5

	if re.search(r"/\d{4}/\d{2}/", href_l):
		score += 3

	if parsed_href.path.count("/") >= 2:
		score += 1

	# Penalize broad hub/index pages so deeper detail pages rank higher.
	if len(path_parts) <= 2:
		score -= 3
	elif len(path_parts) <= 3 and not re.search(r"/\d{4}/\d{2}/", href_l):
		score -= 1

	if path_parts and path_parts[-1] in {
		"insights",
		"resources",
		"blog",
		"news",
		"newsroom",
		"articles",
		"magazine",
	}:
		score -= 4

	if any(noise in href_l for noise in ["/category/", "/tag/", "/author/", "/search", "?page="]):
		score -= 4

	if any(
		noise in href_l
		for noise in ["/privacy", "/terms", "/contact", "/about", "/careers", "/login", "/signup"]
	):
		score -= 5

	return score


def _iter_json_url_candidates(value) -> Iterable[str]:
	if isinstance(value, dict):
		for key, val in value.items():
			if key in {"url", "@id", "mainEntityOfPage"} and isinstance(val, str):
				yield val
			yield from _iter_json_url_candidates(val)
	elif isinstance(value, list):
		for item in value:
			yield from _iter_json_url_candidates(item)


def extract_script_urls(html: str, base_url: str) -> Set[str]:
	out: Set[str] = set()
	selector = Selector(text=html)

	for node in selector.css("script[type*='ld+json']::text").getall():
		candidate = normalize_text(node)
		if not candidate:
			continue
		try:
			payload = json.loads(candidate)
			for raw in _iter_json_url_candidates(payload):
				abs_url = normalize_url(strip_fragment(urljoin(base_url, raw)))
				if abs_url:
					out.add(abs_url)
		except Exception:
			pass

	# Handle escaped URL strings from hydration data blocks.
	for match in re.findall(r'https?:\\?/\\?/[^"\'\s>]+', html):
		raw = match.replace('\\/', '/')
		abs_url = normalize_url(strip_fragment(raw))
		if abs_url:
			out.add(abs_url)

	# Handle relative "url":"/path" entries frequently used in headless CMS payloads.
	for rel in re.findall(r'"url"\s*:\s*"(/[^"#?]{3,})"', html):
		abs_url = normalize_url(strip_fragment(urljoin(base_url, rel.replace('\\/', '/'))))
		if abs_url:
			out.add(abs_url)

	return out


def extract_inner_links(base_url: str, html: str) -> List[str]:
	selector = Selector(text=html)
	base_domain = get_domain_key(base_url)
	scored: List[Tuple[int, str]] = []
	seen = set()

	for anchor in selector.css("a[href]"):
		href_raw = anchor.attrib.get("href", "")
		if not href_raw:
			continue

		href_abs = strip_fragment(urljoin(base_url, href_raw))
		href_abs = normalize_url(href_abs)
		if not href_abs or href_abs in seen:
			continue

		if get_domain_key(href_abs) != base_domain:
			continue

		if strip_fragment(href_abs).rstrip("/") == strip_fragment(base_url).rstrip("/"):
			continue

		anchor_text = normalize_text(anchor.xpath("normalize-space(string())").get())
		in_layout_chrome = bool(anchor.xpath("ancestor::header | ancestor::nav | ancestor::footer").get())
		score = score_candidate_link(base_url, href_abs, anchor_text, in_layout_chrome)
		if score < 2:
			continue

		scored.append((score, href_abs))
		seen.add(href_abs)

	# Add URLs discovered from JSON/structured data for JS-heavy pages.
	for url in extract_script_urls(html, base_url):
		if get_domain_key(url) != base_domain or url in seen:
			continue
		if strip_fragment(url).rstrip("/") == strip_fragment(base_url).rstrip("/"):
			continue
		score = score_candidate_link(base_url, url, "", False)
		if score >= 2:
			scored.append((score, url))
			seen.add(url)

	scored.sort(key=lambda item: item[0], reverse=True)
	return [url for _, url in scored]


def scrape_single_page(url: str, args) -> Tuple[str, str]:
	final_url, html = safe_get(url, args.timeout_seconds, args.retries, args.debug)
	selector = Selector(text=html or "")
	content = extract_content(selector) if html else ""

	if args.js_fallback and (len(content) < args.min_content_chars):
		js_url, js_html = render_with_playwright(url, args.js_timeout_seconds, args.debug)
		if js_html:
			js_content = extract_content(Selector(text=js_html))
			if len(js_content) > len(content):
				final_url = js_url
				content = js_content

	return final_url, content


def process_master(group_index: int, master_url: str, args) -> List[ScrapedRow]:
	rows: List[ScrapedRow] = []

	final_url, html = safe_get(master_url, args.timeout_seconds, args.retries, args.debug)
	master_content = ""
	links: List[str] = []

	if html:
		master_selector = Selector(text=html)
		master_content = extract_content(master_selector)
		links = extract_inner_links(final_url, html)

	if args.js_fallback and (len(links) < args.js_min_inner_links or len(master_content) < args.min_content_chars):
		js_url, js_html = render_with_playwright(final_url, args.js_timeout_seconds, args.debug)
		if js_html:
			js_content = extract_content(Selector(text=js_html))
			js_links = extract_inner_links(js_url, js_html)
			if len(js_content) > len(master_content):
				master_content = js_content
				final_url = js_url
			if len(js_links) > len(links):
				links = js_links
			if args.debug:
				print(f"[debug] JS fallback used for master {master_url}, links={len(js_links)}")

	rows.append(
		ScrapedRow(
			group_index=group_index,
			row_order=0,
			link_id=str(group_index),
			url=normalize_text(final_url or master_url),
			scraped_data=normalize_text(master_content),
		)
	)

	links = links[: max(0, args.max_inner_links)]
	if args.debug:
		print(f"[debug] Master {group_index}: {master_url} -> inner links selected: {len(links)}")

	if not links:
		return rows

	child_workers = min(max(1, args.max_child_workers), len(links))
	with concurrent.futures.ThreadPoolExecutor(max_workers=child_workers) as pool:
		future_map = {
			pool.submit(scrape_single_page, child_url, args): (idx, child_url)
			for idx, child_url in enumerate(links, start=1)
		}
		for future in concurrent.futures.as_completed(future_map):
			child_idx, child_url = future_map[future]
			try:
				final_child_url, child_content = future.result()
			except Exception as exc:
				final_child_url, child_content = child_url, ""
				if args.debug:
					print(f"[debug] Child scrape failed for {child_url}: {exc}")

			rows.append(
				ScrapedRow(
					group_index=group_index,
					row_order=child_idx,
					link_id=f"{group_index}.{child_idx}",
					url=normalize_text(final_child_url or child_url),
					scraped_data=normalize_text(child_content),
				)
			)

	return rows


def flatten_rows_for_csv(rows_by_group: Dict[int, List[ScrapedRow]], blank_rows_between_groups: int) -> List[Dict[str, str]]:
	output: List[Dict[str, str]] = []
	sorted_groups = sorted(rows_by_group.keys())

	for idx, group_index in enumerate(sorted_groups):
		rows = rows_by_group[group_index]
		rows.sort(key=lambda r: (r.row_order, r.link_id))

		emitted_ids = set()
		for row in rows:
			if row.link_id in emitted_ids:
				continue
			emitted_ids.add(row.link_id)
			output.append(
				{
					"link_id": row.link_id,
					"url": row.url,
					"scraped_data": row.scraped_data,
				}
			)

		if idx < len(sorted_groups) - 1:
			for _ in range(blank_rows_between_groups):
				output.append({"link_id": "", "url": "", "scraped_data": ""})

	return output


def write_output_csv(output_csv: str, records: List[Dict[str, str]]):
	os.makedirs(os.path.dirname(output_csv) or ".", exist_ok=True)
	with open(output_csv, "w", newline="", encoding="utf-8-sig") as handle:
		writer = csv.DictWriter(handle, fieldnames=["link_id", "url", "scraped_data"])
		writer.writeheader()
		writer.writerows(records)


def parse_args():
	parser = argparse.ArgumentParser(
		description="Parallel crawler for master URLs and their detail pages with grouped CSV output."
	)
	parser.add_argument("--input-csv", default=DEFAULT_INPUT_CSV)
	parser.add_argument("--output-csv", default=DEFAULT_OUTPUT_CSV)
	parser.add_argument("--max-master-urls", type=int, default=0, help="0 means all URLs")
	parser.add_argument("--max-inner-links", type=int, default=15)
	parser.add_argument("--blank-rows", type=int, default=5)
	parser.add_argument("--max-master-workers", type=int, default=6)
	parser.add_argument("--max-child-workers", type=int, default=6)
	parser.add_argument("--timeout-seconds", type=int, default=18)
	parser.add_argument("--retries", type=int, default=1)
	parser.add_argument("--min-content-chars", type=int, default=120)
	parser.add_argument("--js-fallback", action="store_true")
	parser.add_argument("--js-min-inner-links", type=int, default=5)
	parser.add_argument("--js-timeout-seconds", type=int, default=25)
	parser.add_argument("--debug", action="store_true")
	return parser.parse_args()


def main():
	args = parse_args()
	master_urls = read_master_urls(args.input_csv, args.max_master_urls)
	if not master_urls:
		print("No master URLs found. Exiting.")
		return

	print(f"Master URLs to crawl: {len(master_urls)}")
	print(f"Parallel workers (masters): {max(1, args.max_master_workers)}")
	print(f"Max inner links per master: {args.max_inner_links}")

	rows_by_group: Dict[int, List[ScrapedRow]] = {}
	master_workers = min(max(1, args.max_master_workers), len(master_urls))

	with concurrent.futures.ThreadPoolExecutor(max_workers=master_workers) as pool:
		future_map = {
			pool.submit(process_master, idx, url, args): (idx, url)
			for idx, url in enumerate(master_urls, start=1)
		}

		for future in concurrent.futures.as_completed(future_map):
			idx, url = future_map[future]
			try:
				rows = future.result()
			except Exception as exc:
				if args.debug:
					print(f"[debug] Master crawl crashed for {url}: {exc}")
				rows = [
					ScrapedRow(
						group_index=idx,
						row_order=0,
						link_id=str(idx),
						url=normalize_text(url),
						scraped_data="",
					)
				]
			rows_by_group[idx] = rows

	records = flatten_rows_for_csv(rows_by_group, max(0, args.blank_rows))
	write_output_csv(args.output_csv, records)
	print(f"Saved grouped crawl output to: {args.output_csv}")


if __name__ == "__main__":
	main()
