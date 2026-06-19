from botasaurus.browser import browser, Driver
import pandas as pd
import re
import time
import os
import json
import argparse
from urllib.parse import urlparse


INPUT_CSV = r"C:\MRT Automation\competitors_Sheet2.csv"
OUTPUT_CSV = "scraped_pages2.csv"
PROGRESS_FILE = "scraped_pages_progress.json"

# Limits to avoid very large crawls per seed URL.
MAX_CHILD_LINKS_PER_MASTER = 20
MAX_CONTENT_CHARS = 15000


def normalize_text(text: str) -> str:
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


def get_domain_key(url: str) -> str:
	parsed = urlparse(url)
	host = (parsed.netloc or "").lower().split(":")[0]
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


def append_result_to_csv(rows: list[dict]):
	if not rows:
		return

	row_df = pd.DataFrame(rows, columns=["title", "content", "url"])
	file_exists = os.path.exists(OUTPUT_CSV)
	row_df.to_csv(
		OUTPUT_CSV,
		mode="a",
		header=not file_exists,
		index=False,
		encoding="utf-8-sig",
	)


def load_progress() -> dict:
	if os.path.exists(PROGRESS_FILE):
		try:
			with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
				data = json.load(f)
				old_processed = set(data.get("processed_urls", []))
				return {
					"processed_master_urls": set(data.get("processed_master_urls", [])) or old_processed,
					"processed_page_urls": set(data.get("processed_page_urls", [])),
				}
		except Exception:
			pass
	return {"processed_master_urls": set(), "processed_page_urls": set()}


def save_progress(progress: dict):
	payload = {
		"processed_master_urls": sorted(progress["processed_master_urls"]),
		"processed_page_urls": sorted(progress["processed_page_urls"]),
	}
	with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
		json.dump(payload, f, ensure_ascii=False, indent=2)


def collect_existing_urls_from_output() -> set:
	if not os.path.exists(OUTPUT_CSV):
		return set()

	try:
		existing_df = pd.read_csv(OUTPUT_CSV)
		if "url" not in existing_df.columns:
			return set()
		return set(
			normalize_text(u)
			for u in existing_df["url"].dropna().astype(str).tolist()
			if normalize_text(u)
		)
	except Exception:
		return set()


def should_keep_link(base_url: str, href: str, text: str) -> bool:
	if not href:
		return False

	href_l = href.lower()
	text_l = (text or "").lower()

	if any(bad in href_l for bad in ["#", "javascript:", "mailto:", "tel:"]):
		return False

	parsed_base = urlparse(base_url)
	parsed_href = urlparse(href)

	base_domain = get_domain_key(base_url)
	href_domain = get_domain_key(href)
	if base_domain and href_domain and base_domain != href_domain:
		return False

	if parsed_href.path.count("/") <= 1 and not parsed_href.query:
		return False

	score = 0

	if any(k in text_l for k in ["read more", "learn more", "continue reading", "view post", "more"]):
		score += 3

	if any(k in href_l for k in ["/blog/", "/post", "/article", "/insight", "/news/"]):
		score += 2

	if any(k in text_l for k in ["blog", "article", "insight", "story"]):
		score += 1

	if re.search(r"/\d{4}/\d{2}/", href_l):
		score += 2

	# Deeper paths are usually detail pages.
	if parsed_href.path.count("/") >= 2:
		score += 1

	if any(noise in href_l for noise in ["/category/", "/tag/", "/author/", "/search", "?page="]):
		score -= 2

	if any(noise in href_l for noise in ["/privacy", "/terms", "/contact", "/about", "/careers", "/login", "/signup"]):
		score -= 3

	if any(noise in text_l for noise in ["privacy", "terms", "contact", "about", "careers", "login", "sign up"]):
		score -= 3

	return score >= 2


@browser(
	run_async=False,
	headless=True,
	wait_for_complete_page_load=True,
	max_retry=2,
	reuse_driver=True,
	create_error_logs=True,
)
def scrape_master_and_detail_pages(driver: Driver, data: dict):
	raw_url = normalize_url(data.get("url", ""))
	debug = bool(data.get("debug", False))
	max_child_links = int(data.get("max_child_links", MAX_CHILD_LINKS_PER_MASTER))
	if not raw_url:
		return []

	results = []

	try:
		driver.get(raw_url)
		time.sleep(2)
		master_final_url = normalize_text(driver.current_url) or raw_url
	except Exception:
		return []

	# Collect candidate detail links from common content containers first,
	# then fall back to all anchors.
	child_links = driver.run_js(
		"""
		const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();

		const selectorGroups = [
			'article a[href]',
			'.post a[href]',
			'.blog a[href]',
			'.entry a[href]',
			'.card a[href]',
			'main a[href]',
			'a[href]'
		];

		const seen = new Set();
		const output = [];

		for (const selector of selectorGroups) {
			const anchors = Array.from(document.querySelectorAll(selector));
			for (const a of anchors) {
				const href = a.href ? clean(a.href) : '';
				if (!href || seen.has(href)) continue;

				const text = clean(a.innerText || a.textContent || '');
				const inChrome = !!a.closest('header, nav, footer, [role="navigation"], .menu, .navbar, .breadcrumb, .footer, .header');
				output.push({ href, text, inChrome });
				seen.add(href);
			}
		}

		return output;
		"""
	)

	filtered_child_links = []
	seen_filtered = set()
	rejected_in_chrome = 0
	for item in child_links or []:
		href = normalize_text((item or {}).get("href", ""))
		text = normalize_text((item or {}).get("text", ""))
		in_chrome = bool((item or {}).get("inChrome", False))

		if not href or href in seen_filtered:
			continue

		# Skip links from header/nav/footer unless anchor text strongly suggests article detail.
		if in_chrome and not any(k in text.lower() for k in ["read more", "continue", "view post"]):
			rejected_in_chrome += 1
			continue

		if should_keep_link(master_final_url, href, text):
			filtered_child_links.append(href)
			seen_filtered.add(href)

	filtered_child_links = filtered_child_links[:max_child_links]

	if debug:
		print(f"[debug] Master URL: {master_final_url}")
		print(f"[debug] Raw links found: {len(child_links or [])}")
		print(f"[debug] Rejected from nav/header/footer: {rejected_in_chrome}")
		print(f"[debug] Kept detail links: {len(filtered_child_links)}")

	# If no detail links are found, fall back to scraping the master page itself.
	target_pages = filtered_child_links if filtered_child_links else [master_final_url]

	for page_url in target_pages:
		try:
			driver.get(page_url)
			time.sleep(1.5)

			final_url = normalize_text(driver.current_url) or page_url

			try:
				title = normalize_text(driver.get_text("title"))
			except Exception:
				title = ""

			content = driver.run_js(
				f"""
				const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();

				const blocks = [
					...Array.from(document.querySelectorAll('article p')),
					...Array.from(document.querySelectorAll('main p')),
					...Array.from(document.querySelectorAll('p')),
				];

				let text = blocks
					.map((p) => clean(p.innerText || p.textContent || ''))
					.filter(Boolean)
					.join(' ');

				if (!text) {{
					text = clean(document.body ? document.body.innerText : '');
				}}

				return text.slice(0, {MAX_CONTENT_CHARS});
				"""
			)

			results.append(
				{
					"title": title,
					"content": normalize_text(content),
					"url": final_url,
				}
			)
		except Exception:
			continue

	return results


def parse_args():
	parser = argparse.ArgumentParser(description="Scrape master pages and linked detail pages.")
	parser.add_argument("--reset-progress", action="store_true", help="Ignore saved progress and scrape all master URLs again.")
	parser.add_argument("--debug", action="store_true", help="Print debug information for link discovery.")
	parser.add_argument("--max-child-links", type=int, default=MAX_CHILD_LINKS_PER_MASTER, help="Max detail links scraped per master URL.")
	return parser.parse_args()


def main():
	args = parse_args()

	if not os.path.exists(INPUT_CSV):
		raise FileNotFoundError(f"Input CSV not found: {INPUT_CSV}")

	df = pd.read_csv(INPUT_CSV)
	if df.empty:
		print("Input CSV is empty. Nothing to scrape.")
		return

	url_column = detect_url_column(df)
	print(f"Using URL column: {url_column}")

	master_urls = [normalize_url(v) for v in df[url_column].dropna().tolist()]
	master_urls = [u for u in master_urls if u]

	progress = {"processed_master_urls": set(), "processed_page_urls": set()} if args.reset_progress else load_progress()
	existing_output_urls = collect_existing_urls_from_output()
	progress["processed_page_urls"].update(existing_output_urls)

	# Auto-fix stale progress: if output file is missing/empty but old progress says everything is done,
	# clear master progress so the script actually runs.
	if not os.path.exists(OUTPUT_CSV) and progress["processed_master_urls"] and not progress["processed_page_urls"]:
		print("Detected stale progress with empty output. Resetting processed master URLs.")
		progress["processed_master_urls"].clear()

	remaining_master_urls = [
		u for u in master_urls if normalize_text(u) not in progress["processed_master_urls"]
	]

	print(f"Total master URLs in input: {len(master_urls)}")
	print(f"Already processed master URLs: {len(progress['processed_master_urls'])}")
	print(f"Remaining master URLs: {len(remaining_master_urls)}")

	for i, master_url in enumerate(remaining_master_urls, start=1):
		print(f"[{i}/{len(remaining_master_urls)}] Scraping master URL: {master_url}")

		page_rows = scrape_master_and_detail_pages(
			{"url": master_url, "debug": args.debug, "max_child_links": args.max_child_links}
		)
		if not page_rows:
			progress["processed_master_urls"].add(normalize_text(master_url))
			save_progress(progress)
			continue

		unique_new_rows = []
		for row in page_rows:
			cleaned = {
				"title": normalize_text(row.get("title", "")),
				"content": normalize_text(row.get("content", "")),
				"url": normalize_text(row.get("url", "")),
			}

			if not cleaned["url"]:
				continue
			if cleaned["url"] in progress["processed_page_urls"]:
				continue

			unique_new_rows.append(cleaned)
			progress["processed_page_urls"].add(cleaned["url"])

		if unique_new_rows:
			append_result_to_csv(unique_new_rows)
			print(f"Saved {len(unique_new_rows)} page(s) from {master_url}")
		else:
			print("No new detail pages found to save.")

		progress["processed_master_urls"].add(normalize_text(master_url))
		save_progress(progress)

	print("Done.")
	print(f"Output CSV: {OUTPUT_CSV}")
	print(f"Progress file: {PROGRESS_FILE}")


if __name__ == "__main__":
	main()
