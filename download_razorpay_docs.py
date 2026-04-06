#!/usr/bin/env python3
"""
Crawl and download Razorpay docs pages as Markdown files.

Key behavior:
- Crawls pages under https://razorpay.com/docs/payments and https://razorpay.com/docs/api
- Saves each discovered page as a .md file
- Preserves code blocks as fenced markdown
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional, Set
from urllib.parse import urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as md


BASE_HOST = "razorpay.com"
DEFAULT_START_URL = "https://razorpay.com/docs/payments/"
API_START_URL = "https://razorpay.com/docs/api/"
PAYMENTS_PATH_PREFIX = "/docs/payments"
API_PATH_PREFIX = "/docs/api"
ALLOWED_PATH_PREFIXES = (PAYMENTS_PATH_PREFIX, API_PATH_PREFIX)
DEFAULT_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}


def matched_prefix(path: str) -> Optional[str]:
    for prefix in ALLOWED_PATH_PREFIXES:
        if path == prefix or path.startswith(f"{prefix}/"):
            return prefix
    return None


def normalize_docs_path(path: str) -> str:
    # Some embedded payloads use /api/... or /payments/... without the /docs base.
    if path.startswith("/docs/") or path == "/docs":
        return path
    if path.startswith("/api") or path.startswith("/payments"):
        return f"/docs{path}"
    return path


def normalize_url(url: str, base_url: str) -> Optional[str]:
    absolute = urljoin(base_url, url.strip())
    absolute, _fragment = urldefrag(absolute)
    parsed = urlparse(absolute)

    if parsed.scheme not in {"http", "https"}:
        return None

    if parsed.netloc != BASE_HOST:
        return None

    normalized_path = normalize_docs_path(parsed.path or "/")
    if not matched_prefix(normalized_path):
        return None

    normalized = f"{parsed.scheme}://{parsed.netloc}{normalized_path}"
    if normalized.endswith("/") and normalized != f"https://{BASE_HOST}/":
        normalized = normalized.rstrip("/")
    return normalized


def safe_slug(segment: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", segment.strip("-"))
    return cleaned or "index"


def url_to_output_path(url: str, output_dir: Path) -> Path:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    prefix = matched_prefix(path)
    if not prefix:
        return output_dir / "index.md"

    relative = path.removeprefix(prefix).strip("/")

    # Keep backward compatibility for payments output layout:
    # /docs/payments/... -> <output_dir>/...
    if prefix == PAYMENTS_PATH_PREFIX:
        if not relative:
            return output_dir / "index.md"
        segments = [safe_slug(seg) for seg in relative.split("/") if seg]
        return output_dir.joinpath(*segments).with_suffix(".md")

    # Namespace API docs under api/ to avoid collisions with payments docs.
    if not relative:
        return output_dir / "api" / "index.md"
    segments = [safe_slug(seg) for seg in relative.split("/") if seg]
    return output_dir.joinpath("api", *segments).with_suffix(".md")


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


def extract_code_text(pre_node) -> str:
    # Razorpay often renders each code line inside dedicated containers with
    # separate line-number spans. Reconstruct code from line-content wrappers.
    line_wrappers = pre_node.find_all(
        lambda tag: tag.name == "div"
        and any("CodeLineContainer" in cls for cls in (tag.get("class") or []))
    )
    if line_wrappers:
        lines: List[str] = []
        for wrapper in line_wrappers:
            line_content = wrapper.find(
                lambda tag: tag.name in {"div", "span"}
                and any("CodeLineContent" in cls for cls in (tag.get("class") or []))
            )
            if line_content:
                lines.append(line_content.get_text())
        if lines:
            return "\n".join(lines).rstrip("\n")

    code_node = pre_node.find("code")
    code_text = code_node.get_text() if code_node else pre_node.get_text()
    return code_text.rstrip("\n")


def extract_main_html(soup: BeautifulSoup) -> BeautifulSoup:
    # Razorpay docs pages can use different wrappers by template.
    selectors = [
        "main article",
        "main",
        "article",
        '[role="main"]',
        ".docs-content",
        ".markdown",
    ]
    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            return node
    return soup.body if soup.body else soup


def prune_docs_chrome(main_node: BeautifulSoup) -> None:
    # Remove obvious non-content chrome that often appears inside the docs wrapper.
    noisy_selectors = [
        "nav",
        "aside",
        "footer",
        "header",
        '[role="navigation"]',
        '[aria-label*="breadcrumb" i]',
        '[class*="breadcrumb" i]',
        '[class*="sidebar" i]',
        '[class*="toc" i]',
        '[id*="toc" i]',
        '[class*="search" i]',
    ]
    for selector in noisy_selectors:
        for node in main_node.select(selector):
            node.decompose()

    # Remove known utility sections that are not part of page content.
    removable_headings = {
        "on this page",
        "subscribe to developer updates",
        "was this page helpful?",
    }
    for heading in main_node.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        heading_text = heading.get_text(" ", strip=True).lower()
        if heading_text not in removable_headings:
            continue
        container = heading
        while container.parent and container.parent is not main_node and container.name not in {"section", "article", "div"}:
            container = container.parent
        container.decompose()


def unwrap_block_links(main_node: BeautifulSoup) -> None:
    # markdownify emits malformed multiline links when an <a> wraps block content.
    # Convert those cards into normal content with heading-level links preserved.
    block_tags = {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "ul",
        "ol",
        "table",
        "pre",
        "section",
        "article",
    }
    for anchor in list(main_node.find_all("a", href=True)):
        # Restrict unwrapping to card-like links only; avoid dropping normal inline links.
        has_block_descendant = any(
            child.name in block_tags for child in anchor.find_all(True)
        )
        has_heading = anchor.find(["h1", "h2", "h3", "h4", "h5", "h6"]) is not None
        has_paragraph = anchor.find("p") is not None
        if not (has_block_descendant and has_heading and has_paragraph):
            continue

        href = anchor.get("href", "").strip()
        heading = anchor.find(["h1", "h2", "h3", "h4", "h5", "h6"])
        if heading and href and not heading.find("a"):
            link_tag = main_node.new_tag("a", href=href)
            link_tag.string = heading.get_text(" ", strip=True)
            heading.clear()
            heading.append(link_tag)

        anchor.unwrap()


def rewrite_internal_markdown_links(markdown: str, page_url: str, output_dir: Path) -> str:
    def _replace(match: re.Match[str]) -> str:
        text, raw_target = match.group(1), match.group(2).strip()
        if not raw_target or raw_target.startswith("#"):
            return match.group(0)

        target_base, fragment = urldefrag(raw_target)
        normalized = normalize_url(target_base, page_url)
        if not normalized:
            return match.group(0)

        target_output_path = url_to_output_path(normalized, output_dir)
        workspace_root_link = f"/{output_dir.name}/{target_output_path.relative_to(output_dir).as_posix()}"
        if fragment:
            workspace_root_link = f"{workspace_root_link}#{fragment}"
        return f"[{text}]({workspace_root_link})"

    # Do not rewrite image markdown links (`![alt](url)`).
    return re.sub(r"(?<!!)\[([^\]]+)\]\(([^)]+)\)", _replace, markdown)


def normalize_image_links(markdown: str, page_url: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        alt, raw_target = match.group(1), match.group(2).strip()
        if not raw_target or raw_target.startswith(("http://", "https://", "data:")):
            return match.group(0)
        absolute = urljoin(page_url, raw_target)
        return f"![{alt}]({absolute})"

    return re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _replace, markdown)


def cleanup_heading_links(markdown: str) -> str:
    # Convert headings like "## [Title](...)" into "## Title".
    lines: List[str] = []
    for line in markdown.splitlines():
        updated = re.sub(r"^(#{1,6}) \[([^\]]+)\]\([^)]+\)\s*$", r"\1 \2", line)
        lines.append(updated)
    return "\n".join(lines)


def normalize_inline_breaks(markdown: str) -> str:
    # markdownify often inserts blank lines around inline links and punctuation.
    text = markdown

    # "Create a\n\n[Link](...)\n\n." -> "Create a [Link](...)."
    text = re.sub(
        r"([^\n])\n\n(\s*\[[^\]]+\]\([^)]+\))\n\n(\s*[.,:;])",
        r"\1 \2\3",
        text,
    )

    # "... \n\n[Link](...)\n\n, rest" -> "... [Link](...), rest"
    text = re.sub(
        r"([^\n])\n\n(\s*\[[^\]]+\]\([^)]+\))\n\n(\s*[,])",
        r"\1 \2\3",
        text,
    )

    # "... [Link](...)\n\nword ..." -> "... [Link](...) word ..."
    text = re.sub(
        r"(\[[^\]]+\]\([^)]+\))\n\n([a-z][^\n]*)",
        r"\1 \2",
        text,
    )

    # "... word\n\n[Link](...)\n\nword ..." -> "... word [Link](...) word ..."
    text = re.sub(
        r"([^\n])\n\n(\[[^\]]+\]\([^)]+\))\n\n([a-z][^\n]*)",
        r"\1 \2 \3",
        text,
    )

    return text


def cleanup_noise_lines(markdown: str) -> str:
    lines = markdown.splitlines()
    cleaned: List[str] = []
    skip_exact = {
        "Click to copy",
        "change language",
        "Is this page helpful?",
    }
    contextual_labels = {"Request Parameters", "Response Parameters", "Errors"}

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped in skip_exact:
            continue

        # Drop empty headings emitted by partial markdown conversion.
        if re.fullmatch(r"#{2,6}", stripped):
            continue

        # Remove standalone counters that sit below section labels.
        if re.fullmatch(r"\d{1,3}", stripped):
            prev_non_empty = ""
            for back in range(idx - 1, -1, -1):
                candidate = lines[back].strip()
                if candidate:
                    prev_non_empty = candidate
                    break
            if prev_non_empty in contextual_labels:
                continue

        cleaned.append(line)

    text = "\n".join(cleaned)
    # Normalize excess spaces around inline links/punctuation.
    text = re.sub(r"\s{2,}\[", " [", text)
    text = re.sub(r"\]\s{2,}([.,:;])", r"]\1", text)
    return text


def cleanup_markdown(text: str) -> str:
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

    compact = "\n".join(cleaned).strip() + "\n"
    compact = re.sub(r"\n{3,}", "\n\n", compact)
    return compact


def html_to_markdown_preserve_code(main_node: BeautifulSoup, page_url: str, output_dir: Path) -> str:
    prune_docs_chrome(main_node)
    unwrap_block_links(main_node)

    code_blocks: Dict[str, str] = {}
    pre_nodes = main_node.find_all("pre")

    for idx, pre in enumerate(pre_nodes):
        lang = guess_code_language(pre)
        code_text = extract_code_text(pre)
        token = f"RAZORPAYCODEBLOCKTOKEN{idx}"

        fenced = f"```{lang}\n{code_text}\n```" if lang else f"```\n{code_text}\n```"
        code_blocks[token] = fenced
        pre.replace_with(token)

    html = str(main_node)
    markdown = md(
        html,
        heading_style="ATX",
        bullets="-",
        autolinks=True,
        strip=["script", "style"],
    )

    for token, block in code_blocks.items():
        markdown = markdown.replace(token, block)
        markdown = markdown.replace(token.replace("_", r"\_"), block)

    markdown = rewrite_internal_markdown_links(markdown, page_url, output_dir)
    markdown = normalize_image_links(markdown, page_url)
    markdown = cleanup_heading_links(markdown)
    markdown = normalize_inline_breaks(markdown)
    markdown = cleanup_noise_lines(markdown)
    markdown = cleanup_markdown(markdown)

    header = f"<!-- Source: {page_url} -->\n\n"
    return header + markdown.strip() + "\n"


def extract_links(soup: BeautifulSoup, current_url: str) -> Set[str]:
    discovered: Set[str] = set()
    for anchor in soup.find_all("a", href=True):
        normalized = normalize_url(anchor["href"], current_url)
        if normalized:
            discovered.add(normalized)
    return discovered


def extract_window_assignment(raw_html: str, variable_name: str) -> Optional[str]:
    needle = f"window.{variable_name} = "
    idx = raw_html.find(needle)
    if idx < 0:
        return None

    cursor = idx + len(needle)
    while cursor < len(raw_html) and raw_html[cursor].isspace():
        cursor += 1
    if cursor >= len(raw_html) or raw_html[cursor] not in {"{", "["}:
        return None

    opener = raw_html[cursor]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    quote = ""

    end = cursor
    while end < len(raw_html):
        char = raw_html[end]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                in_string = False
        else:
            if char in {'"', "'"}:
                in_string = True
                quote = char
            elif char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    end += 1
                    break
        end += 1

    if depth != 0:
        return None
    return raw_html[cursor:end]


def _collect_paths(value: object, out: Set[str]) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "path" and isinstance(nested, str) and nested.strip():
                out.add(nested.strip())
            _collect_paths(nested, out)
    elif isinstance(value, list):
        for item in value:
            _collect_paths(item, out)


def extract_links_from_embedded_state(raw_html: str, current_url: str) -> Set[str]:
    discovered: Set[str] = set()
    raw_base = extract_window_assignment(raw_html, "BASE_NAME")
    docs_base = "/docs"
    if raw_base:
        try:
            parsed_base = json.loads(raw_base)
            if isinstance(parsed_base, str) and parsed_base.strip():
                docs_base = parsed_base.strip()
        except json.JSONDecodeError:
            pass

    path_candidates: Set[str] = set()
    for var_name in ("__NAVIGATION__", "__NAVIGATION_V2__"):
        raw_payload = extract_window_assignment(raw_html, var_name)
        if not raw_payload:
            continue
        try:
            parsed_payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            continue
        _collect_paths(parsed_payload, path_candidates)

    for path in path_candidates:
        candidate = path
        if candidate.startswith("/") and not candidate.startswith("/docs"):
            candidate = f"{docs_base.rstrip('/')}{candidate}"
        normalized = normalize_url(candidate, current_url)
        if normalized:
            discovered.add(normalized)
    return discovered


def fetch_page(session: requests.Session, url: str, timeout_s: int = 30) -> Optional[str]:
    try:
        response = session.get(url, timeout=timeout_s)
        # Some Razorpay docs routes can return 406 for non-browser-like requests.
        if response.status_code == 406:
            retry_headers = {
                "Referer": "https://razorpay.com/docs/",
                "Upgrade-Insecure-Requests": "1",
            }
            response = session.get(url, timeout=timeout_s, headers=retry_headers)

        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "text/html" not in content_type:
            return None
        return response.text
    except requests.RequestException as exc:
        print(f"[WARN] Failed {url}: {exc}")
        return None


def crawl_and_download(
    start_urls: List[str],
    output_dir: Path,
    delay_s: float,
    max_pages: Optional[int],
) -> tuple[int, int]:
    output_dir.mkdir(parents=True, exist_ok=True)

    visited: Set[str] = set()
    queued: Set[str] = set()
    queue = deque(start_urls)
    queued.update(start_urls)

    fetched_count = 0
    saved_count = 0

    session = requests.Session()
    session.headers.update(DEFAULT_HTTP_HEADERS)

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

        html = fetch_page(session, current)
        if not html:
            continue

        soup = BeautifulSoup(html, "lxml")
        main_node = extract_main_html(soup)
        markdown = html_to_markdown_preserve_code(main_node, current, output_dir)

        output_path = url_to_output_path(current, output_dir)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8")
        saved_count += 1
        print(f"[SAVE ] {output_path}")

        discovered_links = extract_links(soup, current)
        discovered_links.update(extract_links_from_embedded_state(html, current))
        for nxt in discovered_links:
            if nxt not in visited and nxt not in queued:
                queue.append(nxt)
                queued.add(nxt)

        if delay_s > 0:
            time.sleep(delay_s)

    return fetched_count, saved_count


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download Razorpay docs pages as Markdown files."
    )
    parser.add_argument(
        "--start-url",
        default=DEFAULT_START_URL,
        help=f"Starting URL for crawl (default: {DEFAULT_START_URL})",
    )
    parser.add_argument(
        "--output-dir",
        default="razorpay-docs-md",
        help="Output directory for markdown files (default: razorpay-docs-md)",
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
        "--include-api",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Include crawl seed for https://razorpay.com/docs/api/ "
            "(default: enabled; use --no-include-api to disable)"
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    start = normalize_url(args.start_url, args.start_url)
    if not start:
        raise SystemExit(
            f"Invalid --start-url. Must be under https://{BASE_HOST}{PAYMENTS_PATH_PREFIX} "
            f"or https://{BASE_HOST}{API_PATH_PREFIX}"
        )

    start_urls: List[str] = [start]
    if args.include_api:
        api_seed = normalize_url(API_START_URL, API_START_URL)
        if api_seed and api_seed not in start_urls:
            start_urls.append(api_seed)

    output_dir = Path(args.output_dir).resolve()
    fetched, saved = crawl_and_download(
        start_urls=start_urls,
        output_dir=output_dir,
        delay_s=max(args.delay, 0.0),
        max_pages=args.max_pages,
    )

    print("\nDone.")
    print(f"Fetched pages: {fetched}")
    print(f"Saved markdown files: {saved}")
    print(f"Output directory: {output_dir}")


if __name__ == "__main__":
    main()
