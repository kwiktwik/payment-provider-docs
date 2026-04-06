#!/usr/bin/env python3
"""
Crawl and download PhonePe developer docs pages as Markdown files.

Key behavior:
- Crawls only pages under https://developer.phonepe.com/
- Saves each discovered page as a .md file
- Preserves code blocks (including JSON) exactly as rendered in HTML
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as md


def fix_mojibake(text: str) -> str:
    # Repair common UTF-8 -> Latin-1 mojibake sequences (e.g. "Whatâs").
    markers = ("â", "Â", "ð", "ï")
    if not any(marker in text for marker in markers):
        return text

    try:
        repaired = text.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return text

    original_noise = sum(text.count(marker) for marker in markers)
    repaired_noise = sum(repaired.count(marker) for marker in markers)
    return repaired if repaired_noise < original_noise else text


def normalize_url(url: str, base_url: str) -> Optional[str]:
    absolute = urljoin(base_url, url.strip())
    absolute, _fragment = urldefrag(absolute)
    parsed = urlparse(absolute)

    if parsed.scheme not in {"http", "https"}:
        return None

    if parsed.netloc != "developer.phonepe.com":
        return None

    normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    if normalized.endswith("/") and normalized != "https://developer.phonepe.com/":
        normalized = normalized.rstrip("/")
    return normalized


def safe_slug(segment: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", segment.strip("-"))
    return cleaned or "index"


def url_to_output_path(url: str, output_dir: Path) -> Path:
    parsed = urlparse(url)
    path = parsed.path.strip("/")

    if not path:
        return output_dir / "index.md"

    segments = [safe_slug(seg) for seg in path.split("/") if seg]
    return output_dir.joinpath(*segments).with_suffix(".md")


def page_data_url_for_page(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    slug = path if path else "index"
    return f"https://developer.phonepe.com/page-data/{slug}/page-data.json"


def guess_code_language(pre_node) -> str:
    code = pre_node.find("code")
    classes: List[str] = []

    if pre_node.get("class"):
        classes.extend(pre_node.get("class"))
    if code and code.get("class"):
        classes.extend(code.get("class"))

    for cls in classes:
        cls_lower = cls.lower()
        if cls_lower.startswith("language-"):
            return cls_lower.replace("language-", "", 1)
        if cls_lower in {"json", "javascript", "js", "bash", "sh", "python", "py", "yaml", "yml"}:
            return cls_lower
    return ""


def extract_main_html(soup: BeautifulSoup) -> BeautifulSoup:
    for selector in ["main", "article", '[role="main"]', ".theme-doc-markdown", ".markdown"]:
        node = soup.select_one(selector)
        if node:
            return node
    return soup.body if soup.body else soup


def html_to_markdown_preserve_code(main_node: BeautifulSoup, page_url: str, output_dir: Path) -> str:
    code_blocks: Dict[str, str] = {}
    pre_nodes = main_node.find_all("pre")

    for idx, pre in enumerate(pre_nodes):
        lang = guess_code_language(pre)
        code_node = pre.find("code")
        # get_text() preserves rendered text from syntax-highlighting spans.
        code_text = code_node.get_text() if code_node else pre.get_text()
        code_text = code_text.rstrip("\n")
        fence = f"PHONEPECODEBLOCKTOKEN{idx}"

        fenced = f"```{lang}\n{code_text}\n```" if lang else f"```\n{code_text}\n```"
        code_blocks[fence] = fenced
        pre.replace_with(fence)

    html = str(main_node)
    markdown = md(
        html,
        heading_style="ATX",
        bullets="-",
        autolinks=True,
        strip=["script", "style"],
    )

    for token, block in code_blocks.items():
        # markdownify can escape underscores in placeholder tokens.
        markdown = markdown.replace(token, block)
        markdown = markdown.replace(token.replace("_", r"\_"), block)

    markdown = rewrite_internal_markdown_links(markdown, page_url, output_dir)
    markdown = fix_mojibake(markdown)

    markdown = cleanup_markdown(markdown)
    header = f"<!-- Source: {page_url} -->\n\n"
    return header + markdown.strip() + "\n"


def rewrite_internal_markdown_links(markdown: str, page_url: str, output_dir: Path) -> str:
    page_output_path = url_to_output_path(page_url, output_dir)

    def _resolve_internal_target(raw_target: str) -> Optional[Tuple[str, str]]:
        absolute, fragment = urldefrag(raw_target)
        if not absolute:
            return None

        # Already absolute to docs domain.
        if absolute.startswith(("https://developer.phonepe.com", "http://developer.phonepe.com")):
            normalized = normalize_url(absolute, page_url)
            return (normalized, fragment) if normalized else None

        # Root-relative doc path.
        if absolute.startswith("/"):
            normalized = normalize_url(absolute, "https://developer.phonepe.com/")
            return (normalized, fragment) if normalized else None

        # Some pages contain malformed links like http://payment-gateway/...
        parsed = urlparse(absolute)
        if parsed.scheme in {"http", "https"} and parsed.netloc == "payment-gateway":
            corrected = f"/payment-gateway{parsed.path}"
            normalized = normalize_url(corrected, "https://developer.phonepe.com/")
            return (normalized, fragment) if normalized else None

        # Occasionally links are emitted as "payment-gateway/...".
        if absolute.startswith("payment-gateway/"):
            normalized = normalize_url(f"/{absolute}", "https://developer.phonepe.com/")
            return (normalized, fragment) if normalized else None

        # Already-local markdown links (./foo.md, ../foo.md, foo.md).
        if "://" not in absolute and not absolute.startswith("/"):
            local_target = (page_output_path.parent / absolute).resolve()
            output_dir_abs = output_dir.resolve()
            try:
                rel = local_target.relative_to(output_dir_abs).as_posix()
            except ValueError:
                return None
            normalized = normalize_url(f"/{rel.removesuffix('.md')}", "https://developer.phonepe.com/")
            return (normalized, fragment) if normalized else None

        return None

    def _replace(match: re.Match[str]) -> str:
        text, raw_target = match.group(1), match.group(2).strip()
        if not raw_target:
            return match.group(0)

        # Keep in-page anchors unchanged.
        if raw_target.startswith("#"):
            return match.group(0)

        resolved = _resolve_internal_target(raw_target)
        if not resolved:
            return match.group(0)
        normalized, fragment = resolved

        target_output_path = url_to_output_path(normalized, output_dir)
        workspace_root_link = f"/{output_dir.name}/{target_output_path.relative_to(output_dir).as_posix()}"
        if fragment:
            workspace_root_link = f"{workspace_root_link}#{fragment}"
        return f"[{text}]({workspace_root_link})"

    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _replace, markdown)


def cleanup_markdown(text: str) -> str:
    # Normalize excessive blank lines (without touching fenced code blocks).
    lines = text.splitlines()
    cleaned: List[str] = []
    blank_run = 0
    in_fence = False

    for line in lines:
        if line.strip().startswith("```"):
            in_fence = not in_fence
            cleaned.append(line)
            blank_run = 0
            continue

        if in_fence:
            cleaned.append(line)
            continue

        if line.strip() == "":
            blank_run += 1
            if blank_run <= 1:
                cleaned.append("")
        else:
            blank_run = 0
            cleaned.append(line.rstrip())

    return "\n".join(cleaned).strip() + "\n"


def extract_links(soup: BeautifulSoup, current_url: str) -> Set[str]:
    discovered: Set[str] = set()
    for anchor in soup.find_all("a", href=True):
        normalized = normalize_url(anchor["href"], current_url)
        if normalized:
            discovered.add(normalized)
    return discovered


def fetch_page(session: requests.Session, url: str, timeout_s: int = 30) -> Optional[str]:
    try:
        response = session.get(url, timeout=timeout_s)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "text/html" not in content_type:
            return None
        return response.text
    except requests.RequestException as exc:
        print(f"[WARN] Failed {url}: {exc}")
        return None


def fetch_page_data(
    session: requests.Session,
    page_url: str,
    timeout_s: int = 30,
) -> Optional[Dict[str, Any]]:
    json_url = page_data_url_for_page(page_url)
    try:
        response = session.get(json_url, timeout=timeout_s)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type and not response.text.strip().startswith("{"):
            return None
        return response.json()
    except (requests.RequestException, json.JSONDecodeError):
        return None


def _extract_content_field(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        content_value = value.get("content")
        if isinstance(content_value, str) and content_value.strip():
            return content_value
        for nested in value.values():
            found = _extract_content_field(nested)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_content_field(item)
            if found:
                return found
    return None


def extract_html_from_page_data(page_data: Dict[str, Any]) -> Optional[str]:
    result = page_data.get("result")
    if not isinstance(result, dict):
        return None
    data = result.get("data")
    if not isinstance(data, dict):
        return None
    return _extract_content_field(data)


def extract_links_from_page_data(page_data: Dict[str, Any], current_url: str) -> Set[str]:
    discovered: Set[str] = set()
    result = page_data.get("result")
    if not isinstance(result, dict):
        return discovered
    data = result.get("data")
    if not isinstance(data, dict):
        return discovered

    pages_meta = data.get("allPagesMetaData")
    if isinstance(pages_meta, dict):
        nodes = pages_meta.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                uri = node.get("uri")
                if not isinstance(uri, str):
                    continue
                normalized = normalize_url(uri, current_url)
                if normalized:
                    discovered.add(normalized)
    return discovered


def crawl_and_download(
    start_url: str,
    output_dir: Path,
    delay_s: float,
    max_pages: Optional[int],
    crawl_source: str,
) -> Tuple[int, int]:
    output_dir.mkdir(parents=True, exist_ok=True)

    visited: Set[str] = set()
    queued: Set[str] = set()
    queue = deque([start_url])
    queued.add(start_url)

    fetched_count = 0
    saved_count = 0

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "phonepe-docs-md-downloader/1.0 (+https://developer.phonepe.com/)",
        }
    )

    while queue:
        if max_pages is not None and fetched_count >= max_pages:
            break

        current = queue.popleft()
        queued.discard(current)
        if current in visited:
            continue
        visited.add(current)

        print(f"[FETCH] {current}")
        fetched_count += 1

        markdown: Optional[str] = None
        discovered_links: Set[str] = set()
        used_page_data = False

        if crawl_source in {"auto", "page-data"}:
            page_data = fetch_page_data(session, current)
            if page_data:
                discovered_links.update(extract_links_from_page_data(page_data, current))
                content_html = extract_html_from_page_data(page_data)
                if content_html:
                    content_soup = BeautifulSoup(content_html, "lxml")
                    markdown = html_to_markdown_preserve_code(content_soup, current, output_dir)
                    discovered_links.update(extract_links(content_soup, current))
                    used_page_data = True

        if markdown is None and crawl_source in {"auto", "html"}:
            html = fetch_page(session, current)
            if html:
                soup = BeautifulSoup(html, "lxml")
                main_node = extract_main_html(soup)
                markdown = html_to_markdown_preserve_code(main_node, current, output_dir)
                discovered_links.update(extract_links(soup, current))

        if markdown is None and not discovered_links and crawl_source == "page-data":
            # Some routes (often "/") may not expose page-data JSON. In JSON-only mode,
            # bootstrap crawling by extracting links from HTML without saving page content.
            html = fetch_page(session, current)
            if html:
                soup = BeautifulSoup(html, "lxml")
                discovered_links.update(extract_links(soup, current))

        if markdown is None:
            if discovered_links:
                print(f"[WARN] No page content for {current}, continuing via discovered links")
            else:
                print(f"[WARN] Could not extract content for {current}")
        else:
            output_path = url_to_output_path(current, output_dir)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(markdown, encoding="utf-8")
            saved_count += 1
            source_label = "page-data" if used_page_data else "html"
            print(f"[SAVE ] {output_path} ({source_label})")

        for nxt in discovered_links:
            if nxt not in visited and nxt not in queued:
                queue.append(nxt)
                queued.add(nxt)

        if delay_s > 0:
            time.sleep(delay_s)

    return fetched_count, saved_count


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download PhonePe developer docs pages as Markdown files."
    )
    parser.add_argument(
        "--start-url",
        default="https://developer.phonepe.com/",
        help="Starting URL for crawl (default: https://developer.phonepe.com/)",
    )
    parser.add_argument(
        "--output-dir",
        default="phonepe-docs-md",
        help="Output directory for markdown files (default: phonepe-docs-md)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.5,
        help="Delay between requests in seconds (default: 0.5)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Optional max pages to crawl (useful for testing)",
    )
    parser.add_argument(
        "--crawl-source",
        choices=["auto", "page-data", "html"],
        default="auto",
        help=(
            "Content source mode: auto (try page-data, fallback to html), "
            "page-data (JSON only), html (HTML only). Default: auto."
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    start = normalize_url(args.start_url, args.start_url)
    if not start:
        raise SystemExit("Invalid --start-url. Must be under https://developer.phonepe.com/")

    output_dir = Path(args.output_dir).resolve()
    fetched, saved = crawl_and_download(
        start_url=start,
        output_dir=output_dir,
        delay_s=max(args.delay, 0.0),
        max_pages=args.max_pages,
        crawl_source=args.crawl_source,
    )

    print("\nDone.")
    print(f"Fetched pages: {fetched}")
    print(f"Saved markdown files: {saved}")
    print(f"Output directory: {output_dir}")


if __name__ == "__main__":
    main()
