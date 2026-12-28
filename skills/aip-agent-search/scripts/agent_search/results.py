"""Project upstream data into compact results without losing link provenance."""

import re
from urllib.parse import urlsplit

from .errors import SearchError

_CITATION = re.compile(r"(?:\[([^\]\n]{1,250})\]\()?(https?://[^\s<>\"'\x60\[\]，。；！？、（）]+)")


def links(text):
    for match in _CITATION.finditer(text):
        title, url = match.groups()
        url = url.rstrip(".,;:!?*")
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        yield {"title": title, "url": url}


def sources(rows, provider, *, include_content=False):
    output, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url", "")
        if not isinstance(url, str) or url in seen:
            continue
        try:
            parts = urlsplit(url)
            if (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or parts.username is not None
            ):
                continue
        except ValueError:
            continue
        seen.add(url)
        snippet = str(row.get("snippet") or row.get("summary") or "")
        result = {
            "title": str(row.get("title") or url),
            "url": url,
            "snippet": snippet[:2000],
            "provider": provider,
        }
        for field in ("date", "site_name", "authority", "rerank_score", "domain", "ref_id", "mime"):
            value = row.get(field)
            if isinstance(value, (int, float, str)) and value != "":
                result[field] = value
        if len(snippet) > 2000:
            result["snippet_truncated"] = True
        if include_content:
            result["content"] = row.get("content") if isinstance(row.get("content"), str) else ""
        output.append(result)
    return output


def page(items, limit, *, answer=None, usage=None):
    if not items:
        raise SearchError("no_results", "没有返回可用的来源链接")
    result = {"results": items[:limit], "available_results": len(items)}
    if answer is not None:
        result.update(answer=answer[:12000], usage=usage)
        if len(answer) > 12000:
            result["answer_truncated"] = True
    return result


def _objects(value):
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def grok_results(data, limit, tool):
    """Never use a URL from generated prose as independent evidence of a search."""
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        raise SearchError("invalid_response", "Grok 的 usage 格式无效")
    counters = usage.get("server_side_tool_usage_details") or {}
    count = counters.get(f"{tool}_calls") if isinstance(counters, dict) else None
    performed = isinstance(count, int) and count > 0
    hits, opened, annotations, text = [], [], [], []
    for item in _objects(data.get("output")):
        if item.get("type") == "web_search_call":
            action = item.get("action") or {}
            if not isinstance(action, dict) or item.get("status") in ("failed", "incomplete"):
                continue
            performed = True
            hits.extend(_objects(action.get("sources")))
            if action.get("type") == "open_page":
                opened.append(action)
        if item.get("type") != "message":
            continue
        for block in _objects(item.get("content")):
            if block.get("type") != "output_text":
                continue
            if isinstance(block.get("text"), str):
                text.append(block["text"])
            for mark in _objects(block.get("annotations")):
                if mark.get("type") == "url_citation":
                    annotations.append(mark.get("url_citation", mark))
    if not performed:
        raise SearchError("search_not_performed", "Grok 未报告实际调用搜索工具")

    answer = "\n".join(text)
    # A URL can be returned by several different parts of the Responses API.
    by_url = {}
    for origin, rows in (("open_page", opened), ("search", hits), ("url_citation", annotations)):
        for row in sources(rows, "grok"):
            url = row["url"]
            entry = by_url.setdefault(url, {**row, "evidence": []})
            entry["evidence"].append(origin)
            if entry["title"] == url:
                entry["title"] = row["title"]
            if not entry["snippet"]:
                entry["snippet"] = row["snippet"]

    cited = [row["url"] for row in sources(links(answer), "grok")]
    # Exact URL overlap affects ranking. It does not prove the claims in the answer.
    order = dict.fromkeys([*cited, *by_url])
    ordered = [by_url[url] for url in order if url in by_url]
    result = page(ordered, limit, answer=answer, usage=usage)
    result["answer_links"] = [
        {"url": url, "evidence": by_url.get(url, {}).get("evidence", [])} for url in cited
    ]
    result["opened_urls"] = [url for url, row in by_url.items() if "open_page" in row["evidence"]]
    return result
