import argparse
import asyncio
import csv
import os
import re
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse, urlunparse

import pandas as pd
from parsel import Selector

try:
	import scrapy
	from scrapy.crawler import CrawlerProcess
except ImportError as exc:
	raise SystemExit(
		"Scrapy is required. Install it with: pip install scrapy\n"
		f"Details: {exc}"
	)

try:
	from playwright.async_api import async_playwright
	PLAYWRIGHT_AVAILABLE = True
except Exception:
	PLAYWRIGHT_AVAILABLE = False


DEFAULT_INPUT_CSV = r"C:\MRT Automation\competitors_Sheet2.csv"
DEFAULT_OUTPUT_CSV = r"C:\MRT Automation\scraped_crawl_output.csv"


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


def score_candidate_link(base_url: str, href: str, anchor_text: str, in_layout_chrome: bool) -> int:
	href_l = href.lower()
	text_l = anchor_text.lower()
	parsed_href = urlparse(href)

	if any(prefix in href_l for prefix in ["javascript:", "mailto:", "tel:"]):
		return -999

	score = 0

	if in_layout_chrome:
		score -= 3

	if any(k in text_l for k in ["read more", "continue", "view post", "full story", "read article"]):
		score += 5

	if any(k in href_l for k in ["/blog/", "/post", "/article", "/insight", "/news/"]):
		score += 3

	if re.search(r"/\d{4}/\d{2}/", href_l):
		score += 2

	if parsed_href.path.count("/") >= 2:
		score += 1

	if any(noise in href_l for noise in ["/category/", "/tag/", "/author/", "/search", "?page="]):
		score -= 4

	if any(noise in href_l for noise in ["/privacy", "/terms", "/contact", "/about", "/careers", "/login", "/signup"]):
		score -= 5

	return score


@dataclass
class ScrapedRow:
	group_index: int
	row_order: int
	link_id: str
	url: str
	scraped_data: str


class MasterInnerCrawler(scrapy.Spider):
	name = "master_inner_crawler"

	custom_settings = {
		"ROBOTSTXT_OBEY": False,
		"USER_AGENT": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
		"(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
		"DOWNLOAD_TIMEOUT": 30,
		"RETRY_TIMES": 1,
		"LOG_LEVEL": "ERROR",
		"CONCURRENT_REQUESTS": 4,
	}

	def __init__(
		self,
		master_urls: List[str],
		max_inner_links: int = 15,
		debug: bool = False,
		js_fallback: bool = False,
		js_min_inner_links: int = 3,
		js_timeout_seconds: int = 25,
		*args,
		**kwargs,
	):
		super().__init__(*args, **kwargs)
		self.master_urls = master_urls
		self.max_inner_links = max_inner_links
		self.debug = debug
		self.js_fallback = js_fallback
		self.js_min_inner_links = js_min_inner_links
		self.js_timeout_ms = max(5, js_timeout_seconds) * 1000
		self.rows_by_group: Dict[int, List[ScrapedRow]] = {}
		self._warned_no_playwright = False

	def start_requests(self):
		for idx, master_url in enumerate(self.master_urls, start=1):
			yield scrapy.Request(
				master_url,
				callback=self.parse_master,
				errback=self.on_master_error,
				meta={"group_index": idx, "source_master": master_url},
				dont_filter=True,
			)

	def parse_master(self, response):
		group_index = int(response.meta["group_index"])
		source_master = response.meta["source_master"]

		master_content = self.extract_page_content(response)
		selected_links = self.extract_inner_links(response)

		if self.js_fallback and (len(selected_links) < self.js_min_inner_links or len(master_content) < 120):
			js_result = self.render_with_playwright(response.url)
			if js_result:
				rendered_url = js_result["url"]
				selector = Selector(text=js_result["html"])
				js_links = self.extract_inner_links_from_selector(selector, rendered_url)
				if len(js_links) > len(selected_links):
					selected_links = js_links

				js_content = self.extract_content_from_selector(selector)
				if len(js_content) > len(master_content):
					master_content = js_content

				if self.debug:
					print(f"[debug] JS fallback used for master: {rendered_url}")

		self.add_row(
			group_index=group_index,
			row_order=0,
			link_id=str(group_index),
			url=response.url,
			scraped_data=master_content,
		)
		selected_links = selected_links[: self.max_inner_links]

		if self.debug:
			print(f"[debug] {source_master}")
			print(f"[debug] Selected inner links: {len(selected_links)}")

		for child_idx, child_url in enumerate(selected_links, start=1):
			yield scrapy.Request(
				child_url,
				callback=self.parse_inner,
				errback=self.on_inner_error,
				meta={
					"group_index": group_index,
					"child_idx": child_idx,
					"child_url": child_url,
				},
				dont_filter=True,
			)

	def parse_inner(self, response):
		group_index = int(response.meta["group_index"])
		child_idx = int(response.meta["child_idx"])
		page_content = self.extract_page_content(response)

		if self.js_fallback and len(page_content) < 120:
			js_result = self.render_with_playwright(response.url)
			if js_result:
				selector = Selector(text=js_result["html"])
				js_content = self.extract_content_from_selector(selector)
				if len(js_content) > len(page_content):
					page_content = js_content
				if self.debug:
					print(f"[debug] JS fallback used for inner: {js_result['url']}")

		self.add_row(
			group_index=group_index,
			row_order=child_idx,
			link_id=f"{group_index}.{child_idx}",
			url=response.url,
			scraped_data=page_content,
		)

	def on_master_error(self, failure):
		request = failure.request
		group_index = int(request.meta["group_index"])
		source_master = request.meta["source_master"]

		self.add_row(
			group_index=group_index,
			row_order=0,
			link_id=str(group_index),
			url=source_master,
			scraped_data="",
		)

	def on_inner_error(self, failure):
		request = failure.request
		group_index = int(request.meta["group_index"])
		child_idx = int(request.meta["child_idx"])
		child_url = request.meta["child_url"]

		self.add_row(
			group_index=group_index,
			row_order=child_idx,
			link_id=f"{group_index}.{child_idx}",
			url=child_url,
			scraped_data="",
		)

	def add_row(self, group_index: int, row_order: int, link_id: str, url: str, scraped_data: str):
		rows = self.rows_by_group.setdefault(group_index, [])
		rows.append(
			ScrapedRow(
				group_index=group_index,
				row_order=row_order,
				link_id=link_id,
				url=normalize_text(url),
				scraped_data=normalize_text(scraped_data),
			)
		)

	def extract_page_content(self, response) -> str:
		return self.extract_content_from_selector(response)

	def extract_content_from_selector(self, selector_or_response) -> str:
		def clean_blocks(values: List[str]) -> str:
			cleaned = [normalize_text(v) for v in values if normalize_text(v)]
			text = " ".join(cleaned)
			text = re.sub(r"(window\.___|self\.__next_f|webpack|__NEXT_DATA__)[^\n\r]*", " ", text, flags=re.IGNORECASE)
			text = re.sub(r"\s+", " ", text).strip()
			return text[:20000]

		article_text = selector_or_response.xpath(
			"//article//*[not(self::script or self::style or self::noscript or self::template)]/text()"
		).getall()
		if article_text:
			text = clean_blocks(article_text)
			if len(text) >= 120:
				return text

		main_text = selector_or_response.xpath(
			"//main//*[not(self::script or self::style or self::noscript or self::template)]/text()"
		).getall()
		if main_text:
			text = clean_blocks(main_text)
			if len(text) >= 120:
				return text

		body_text = selector_or_response.xpath(
			"//body//*[not(self::script or self::style or self::noscript or self::template)]/text()"
		).getall()
		return clean_blocks(body_text)

	def extract_inner_links(self, response) -> List[str]:
		return self.extract_inner_links_from_selector(response, response.url)

	def extract_inner_links_from_selector(self, selector_or_response, base_url: str) -> List[str]:
		base_domain = get_domain_key(base_url)
		scored: List[tuple[int, str]] = []
		seen = set()

		for anchor in selector_or_response.css("a[href]"):
			href_raw = anchor.attrib.get("href", "")
			if not href_raw:
				continue

			href_abs = strip_fragment(urljoin(base_url, href_raw))
			href_abs = normalize_url(href_abs)
			if not href_abs or href_abs in seen:
				continue

			if get_domain_key(href_abs) != base_domain:
				continue

			anchor_text = normalize_text(anchor.xpath("normalize-space(string())").get())

			in_layout_chrome = bool(anchor.xpath("ancestor::header | ancestor::nav | ancestor::footer").get())
			score = score_candidate_link(base_url, href_abs, anchor_text, in_layout_chrome)
			if score < 2:
				continue

			scored.append((score, href_abs))
			seen.add(href_abs)

		scored.sort(key=lambda t: t[0], reverse=True)
		return [url for _, url in scored]

	def ensure_playwright_available(self) -> bool:
		if not PLAYWRIGHT_AVAILABLE:
			if not self._warned_no_playwright:
				self._warned_no_playwright = True
				print("[warn] Playwright not installed. Install with: pip install playwright; playwright install chromium")
			return False
		return True

	def _playwright_render_worker(self, url: str, output: Dict[str, str]):
		async def _run():
			async with async_playwright() as pw:
				browser = await pw.chromium.launch(headless=True)
				page = await browser.new_page()
				await page.goto(url, wait_until="domcontentloaded", timeout=self.js_timeout_ms)
				await page.wait_for_timeout(1200)
				output["html"] = await page.content() or ""
				output["url"] = page.url or url
				await browser.close()

		if os.name == "nt":
			loop = asyncio.ProactorEventLoop()
			try:
				asyncio.set_event_loop(loop)
				loop.run_until_complete(_run())
			finally:
				loop.close()
				asyncio.set_event_loop(None)
		else:
			asyncio.run(_run())

	def render_with_playwright(self, url: str) -> Optional[Dict[str, str]]:
		if not self.ensure_playwright_available():
			return None

		output: Dict[str, str] = {}
		error_holder: Dict[str, str] = {}

		def _target():
			try:
				self._playwright_render_worker(url, output)
			except Exception as exc:
				error_holder["error"] = str(exc)

		thread = threading.Thread(target=_target, daemon=True)
		try:
			thread.start()
			thread.join(timeout=(self.js_timeout_ms / 1000) + 10)
			if thread.is_alive():
				return None
			if error_holder:
				if not self._warned_no_playwright:
					self._warned_no_playwright = True
					print(f"[warn] Playwright browser failed to launch: {error_holder['error']}")
				return None
			if not output.get("html"):
				return None
			return {"url": output.get("url", url), "html": output["html"]}
		except Exception:
			return None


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


def write_output_csv(output_csv: str, records: List[Dict[str, str]]):
	os.makedirs(os.path.dirname(output_csv) or ".", exist_ok=True)
	with open(output_csv, "w", newline="", encoding="utf-8-sig") as handle:
		writer = csv.DictWriter(handle, fieldnames=["link_id", "url", "scraped_data"])
		writer.writeheader()
		writer.writerows(records)


def parse_args():
	parser = argparse.ArgumentParser(
		description="Crawl each master URL and scrape up to N inner links with grouped CSV output."
	)
	parser.add_argument("--input-csv", default=DEFAULT_INPUT_CSV)
	parser.add_argument("--output-csv", default=DEFAULT_OUTPUT_CSV)
	parser.add_argument("--max-inner-links", type=int, default=15)
	parser.add_argument("--max-master-urls", type=int, default=0, help="0 means all URLs")
	parser.add_argument("--blank-rows", type=int, default=5)
	parser.add_argument("--js-fallback", action="store_true", help="Use Playwright-rendered fallback on JS-heavy pages.")
	parser.add_argument("--js-min-inner-links", type=int, default=3, help="Use JS fallback when static link count is below this.")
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
	print(f"Max inner links per master: {args.max_inner_links}")

	process = CrawlerProcess(settings={"LOG_LEVEL": "ERROR"})
	crawler = process.create_crawler(MasterInnerCrawler)
	process.crawl(
		crawler,
		master_urls=master_urls,
		max_inner_links=args.max_inner_links,
		js_fallback=args.js_fallback,
		js_min_inner_links=args.js_min_inner_links,
		js_timeout_seconds=args.js_timeout_seconds,
		debug=args.debug,
	)
	process.start()

	spider = crawler.spider
	records = flatten_rows_for_csv(spider.rows_by_group, args.blank_rows)

	write_output_csv(args.output_csv, records)
	print(f"Saved grouped crawl output to: {args.output_csv}")


if __name__ == "__main__":
	main()
