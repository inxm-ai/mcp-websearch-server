#!/usr/bin/env python3
"""DDGS experiment: baseline SearXNG engines vs DDGS, from the SearXNG pod.

`collect` runs inside the SearXNG container (searxng.ddgs.enabled=true), so
every request leaves from the pod's egress IP, and prints raw JSON:

    kubectl --context aws-qa -n orchestrator exec -i deploy/ext-mcp-websearch-server-searxng \
      -c searxng -- python3 - collect < scripts/ddgs-qa-compare.py > ddgs-raw.json

`report` runs anywhere and summarizes it. Whether a URL is relevant is a
judgment: pass a TSV of `<url>\t<1|0>` lines with --labels to count only
those marked 1; without it, unique URLs are reported unlabeled.

    python3 scripts/ddgs-qa-compare.py report ddgs-raw.json [--labels labels.tsv]

Arms. The baseline is what the MCP server's `search` asks SearXNG for.
General queries: baseline = categories=general, ddgs = engines=ddgs text.
News queries: baseline = topic=news as the MCP server runs it (days=7):
categories=news and categories=general, both time_range=week, sent at once,
news results first, merged; ddgs = the sidecar's /search/news?timelimit=w
directly, because SearXNG's json_engine drops DDGS's publication dates.

A call counts as `failed`, never as an empty result, when SearXNG lists the
selected engine (or, with no results, any engine) as unresponsive, or when
DDGS answers HTTP 500: DDGS returns 500 "No results found." both for blocked
backends and for genuinely empty ones. A URL is unique to an arm when the
other arm answered (ok or a valid empty) without it; against a failed arm
no uniqueness is counted. A news date counts as within 7 days only when it
is not after collection.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

SEARXNG_URL = "http://127.0.0.1:8080/search"
DDGS_NEWS_URL = "http://127.0.0.1:4479/search/news"
DDGS_ENGINE = "ddgs text"
LANGUAGE = "en"
DDGS_REGION = "us-en"
NEWS_TIME_RANGE = "week"
# The SearXNG categories the MCP server's topic=news searches, in merge order.
MCP_NEWS_CATEGORIES = ("news", "general")
DDGS_NEWS_TIMELIMIT = "w"
NEWS_WINDOW = timedelta(days=7)
TOP_N = 10
HTTP_OK = 200
REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_PAUSE_SECONDS = 5.0
TRACKING_PARAMETER_PREFIXES = ("utm_",)

GENERAL_QUERIES = (
    "rust async runtime comparison",
    "kubernetes native sidecar containers",
    "postgres logical replication slots",
    "opentelemetry collector tail sampling",
    "helm chart values schema validation",
    "searxng json engine configuration",
    "eu ai act general purpose ai obligations",
    "api rate limiting token bucket",
)
NEWS_QUERIES = (
    "openai",
    "anthropic",
    "european central bank interest rates",
    "kubernetes release",
    "aws outage",
    "nvidia earnings",
)


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Hit:
    url: str
    title: str
    engine: str
    date: str


@dataclass(frozen=True)
class Call:
    status: str  # ok | empty | failed
    http_status: int
    latency_ms: float
    error: str = ""
    unresponsive_engines: list[list[str]] = field(default_factory=list)
    results: list[Hit] = field(default_factory=list)


def as_object(value: object) -> dict[str, object]:
    return (
        {str(key): item for key, item in value.items()}
        if isinstance(value, dict)
        else {}
    )


def as_list(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


def as_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def get_json(
    url: str, parameters: dict[str, str]
) -> tuple[int, dict[str, object] | None, float, str]:
    """(HTTP status or 0, parsed body or None, latency ms, error text)."""
    full_url = f"{url}?{urllib.parse.urlencode(parameters)}"
    started = time.monotonic()
    try:
        with urllib.request.urlopen(
            full_url, timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            body = response.read()
            status = int(response.status)
    except urllib.error.HTTPError as error:
        latency = (time.monotonic() - started) * 1000
        return error.code, None, latency, error.read().decode("utf-8", "replace")[:300]
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        return 0, None, (time.monotonic() - started) * 1000, repr(error)
    latency = (time.monotonic() - started) * 1000
    try:
        return status, as_object(json.loads(body)), latency, ""
    except json.JSONDecodeError as error:
        return status, None, latency, f"undecodable body: {error}"


def searxng_call(
    query: str, extra: dict[str, str], selected_engine: str | None
) -> Call:
    parameters = {"q": query, "format": "json", "language": LANGUAGE, **extra}
    status, body, latency, error = get_json(SEARXNG_URL, parameters)
    if body is None:
        return Call(
            status="failed", http_status=status, latency_ms=latency, error=error
        )
    unresponsive = [
        [as_text(part) for part in as_list(entry)]
        for entry in as_list(body.get("unresponsive_engines"))
    ]
    results = [
        Hit(
            url=as_text(item.get("url")),
            title=as_text(item.get("title")),
            engine=as_text(item.get("engine")),
            date=as_text(item.get("publishedDate")),
        )
        for item in map(as_object, as_list(body.get("results")))
    ]
    selected_failed = selected_engine is not None and any(
        entry[:1] == [selected_engine] for entry in unresponsive
    )
    if selected_failed or (not results and unresponsive):
        outcome = "failed"
    elif not results:
        outcome = "empty"
    else:
        outcome = "ok"
    return Call(
        status=outcome,
        http_status=status,
        latency_ms=latency,
        unresponsive_engines=unresponsive,
        results=results,
    )


def mcp_news_call(query: str) -> Call:
    """topic=news as the MCP server runs it: both categories at once, news
    results first. Failed only when neither category answered anything."""
    extra = {"time_range": NEWS_TIME_RANGE}
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(MCP_NEWS_CATEGORIES)) as pool:
        parts = list(
            pool.map(
                lambda category: searxng_call(
                    query, {"categories": category, **extra}, selected_engine=None
                ),
                MCP_NEWS_CATEGORIES,
            )
        )
    latency = (time.monotonic() - started) * 1000
    results = [hit for part in parts for hit in part.results]
    unresponsive = [entry for part in parts for entry in part.unresponsive_engines]
    errors = "; ".join(
        f"{category}: {part.error}"
        for category, part in zip(MCP_NEWS_CATEGORIES, parts)
        if part.error
    )
    if results:
        outcome = "ok"
    elif all(part.status == "empty" for part in parts):
        outcome = "empty"
    else:
        outcome = "failed"
    return Call(
        status=outcome,
        http_status=max(part.http_status for part in parts),
        latency_ms=latency,
        error=errors,
        unresponsive_engines=unresponsive,
        results=results,
    )


def ddgs_news_call(query: str) -> Call:
    parameters = {
        "query": query,
        "region": DDGS_REGION,
        "safesearch": "off",
        "timelimit": DDGS_NEWS_TIMELIMIT,
        "max_results": str(TOP_N),
    }
    status, body, latency, error = get_json(DDGS_NEWS_URL, parameters)
    if status != HTTP_OK or body is None:
        return Call(
            status="failed", http_status=status, latency_ms=latency, error=error
        )
    results = [
        Hit(
            url=as_text(item.get("url")),
            title=as_text(item.get("title")),
            engine=as_text(item.get("source")),
            date=as_text(item.get("date")),
        )
        for item in map(as_object, as_list(body.get("results")))
    ]
    return Call(
        status="ok" if results else "empty",
        http_status=status,
        latency_ms=latency,
        results=results,
    )


def collect(pause_seconds: float) -> dict[str, object]:
    runs: list[dict[str, object]] = []
    plan = [("general", query) for query in GENERAL_QUERIES] + [
        ("news", query) for query in NEWS_QUERIES
    ]
    for kind, query in plan:
        if kind == "general":
            baseline = searxng_call(
                query, {"categories": "general"}, selected_engine=None
            )
            time.sleep(pause_seconds)
            ddgs = searxng_call(
                query, {"engines": DDGS_ENGINE}, selected_engine=DDGS_ENGINE
            )
        else:
            baseline = mcp_news_call(query)
            time.sleep(pause_seconds)
            ddgs = ddgs_news_call(query)
        log(f"{kind:7} {query!r}: baseline {baseline.status}, ddgs {ddgs.status}")
        runs.append(
            {
                "kind": kind,
                "query": query,
                "baseline": asdict(baseline),
                "ddgs": asdict(ddgs),
            }
        )
        time.sleep(pause_seconds)
    return {"collected_at": datetime.now(UTC).isoformat(), "top_n": TOP_N, "runs": runs}


def load_call(value: object) -> Call:
    raw = as_object(value)
    latency = raw.get("latency_ms")
    http_status = raw.get("http_status")
    return Call(
        status=as_text(raw.get("status")),
        http_status=http_status if isinstance(http_status, int) else 0,
        latency_ms=float(latency) if isinstance(latency, (int, float)) else 0.0,
        error=as_text(raw.get("error")),
        unresponsive_engines=[
            [as_text(part) for part in as_list(entry)]
            for entry in as_list(raw.get("unresponsive_engines"))
        ],
        results=[
            Hit(
                url=as_text(item.get("url")),
                title=as_text(item.get("title")),
                engine=as_text(item.get("engine")),
                date=as_text(item.get("date")),
            )
            for item in map(as_object, as_list(raw.get("results")))
        ],
    )


def normalize_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    query = urllib.parse.urlencode(
        [
            (key, value)
            for key, value in urllib.parse.parse_qsl(
                parts.query, keep_blank_values=True
            )
            if not key.lower().startswith(TRACKING_PARAMETER_PREFIXES)
        ]
    )
    path = parts.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(("", host, path, query, ""))


def top_hits(results: list[Hit], top_n: int) -> list[Hit]:
    """The first top_n results with distinct normalized URLs, in rank order."""
    seen: set[str] = set()
    top: list[Hit] = []
    for hit in results:
        key = normalize_url(hit.url)
        if hit.url and key not in seen:
            seen.add(key)
            top.append(hit)
        if len(top) == top_n:
            break
    return top


def parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class DateCoverage:
    results: int
    dated: int
    parseable: int
    within_week: int


def date_coverage(top: list[Hit], collected_at: datetime) -> DateCoverage:
    dates = [parse_date(hit.date) for hit in top]
    return DateCoverage(
        results=len(top),
        dated=sum(1 for hit in top if hit.date),
        parseable=sum(1 for date in dates if date is not None),
        within_week=sum(
            1
            for date in dates
            if date is not None and timedelta(0) <= collected_at - date <= NEWS_WINDOW
        ),
    )


def load_labels(path: str | None) -> dict[str, bool]:
    if path is None:
        return {}
    labels: dict[str, bool] = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip() or line.startswith("#"):
                continue
            url, _, mark = line.rstrip("\n").partition("\t")
            labels[normalize_url(url)] = mark.strip() == "1"
    return labels


def label_name(label: bool | None) -> str:
    if label is None:
        return "unlabelled"
    return "relevant" if label else "not relevant"


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


@dataclass
class ArmTotals:
    outcomes: dict[str, int] = field(
        default_factory=lambda: {"ok": 0, "empty": 0, "failed": 0}
    )
    latencies: list[float] = field(default_factory=list)
    unique: int = 0
    unique_relevant: int = 0
    unlabelled: int = 0
    news_results: int = 0
    news_dated: int = 0
    news_within_week: int = 0


ARMS = ("baseline", "ddgs")


def report(raw_path: str, labels_path: str | None) -> None:
    with open(raw_path, encoding="utf-8") as handle:
        raw = as_object(json.load(handle))
    labels = load_labels(labels_path)
    top_n_value = raw.get("top_n")
    top_n = top_n_value if isinstance(top_n_value, int) else TOP_N
    collected_text = as_text(raw.get("collected_at"))
    collected_at = parse_date(collected_text) or datetime.now(UTC)
    totals = {arm: ArmTotals() for arm in ARMS}
    print(
        f"# DDGS experiment, collected {collected_text}, top {top_n} after URL dedup\n"
    )
    for run in map(as_object, as_list(raw.get("runs"))):
        kind = as_text(run.get("kind"))
        calls = {arm: load_call(run.get(arm)) for arm in ARMS}
        tops = {
            arm: top_hits(calls[arm].results, top_n)
            if calls[arm].status == "ok"
            else []
            for arm in ARMS
        }
        top_urls = {arm: [normalize_url(hit.url) for hit in tops[arm]] for arm in ARMS}
        print(f"## {kind}: {as_text(run.get('query'))}")
        for arm, other in (("baseline", "ddgs"), ("ddgs", "baseline")):
            call = calls[arm]
            total = totals[arm]
            total.outcomes[call.status] = total.outcomes.get(call.status, 0) + 1
            total.latencies.append(call.latency_ms)
            line = f"- {arm}: {call.status}, {call.latency_ms:.0f} ms"
            if call.unresponsive_engines:
                line += f", unresponsive {call.unresponsive_engines}"
            if call.error:
                line += f", error {call.error!r}"
            # A valid empty answer is an empty set; a failed one is unknown.
            if call.status == "ok" and calls[other].status in ("ok", "empty"):
                unique = [url for url in top_urls[arm] if url not in top_urls[other]]
                relevant = [url for url in unique if labels.get(url) is True]
                unlabelled = [url for url in unique if url not in labels]
                total.unique += len(unique)
                total.unique_relevant += len(relevant)
                total.unlabelled += len(unlabelled)
                line += f", {len(unique)} unique URLs ({len(relevant)} labelled relevant, {len(unlabelled)} unlabelled)"
                for url in unique:
                    line += f"\n    - {url} [{label_name(labels.get(url))}]"
            elif call.status == "ok":
                line += f", no uniqueness: {other} {calls[other].status}"
            if kind == "news" and call.status == "ok":
                coverage = date_coverage(tops[arm], collected_at)
                total.news_results += coverage.results
                total.news_dated += coverage.parseable
                total.news_within_week += coverage.within_week
                line += (
                    f", dates {coverage.parseable}/{coverage.results} parseable"
                    f" ({coverage.dated} present), {coverage.within_week} within 7 days"
                )
            print(line)
        print()
    print("## Totals")
    for arm, total in totals.items():
        outcomes = total.outcomes
        line = f"- {arm}: ok {outcomes['ok']}, empty {outcomes['empty']}, failed {outcomes['failed']}"
        if total.latencies:
            line += (
                f"; latency median {statistics.median(total.latencies):.0f} ms,"
                f" p95 {percentile(total.latencies, 0.95):.0f} ms"
            )
        line += f"; unique URLs {total.unique} ({total.unique_relevant} labelled relevant, {total.unlabelled} unlabelled)"
        if total.news_results:
            line += (
                f"; news dates {total.news_dated}/{total.news_results}"
                f", within 7 days {total.news_within_week}/{total.news_results}"
            )
        print(line)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    collect_parser = commands.add_parser(
        "collect", help="query both arms from inside the SearXNG pod"
    )
    collect_parser.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help="seconds between calls",
    )
    report_parser = commands.add_parser("report", help="summarize a collect run")
    report_parser.add_argument("raw")
    report_parser.add_argument("--labels", help="TSV of <url>\\t<1|0> relevance labels")
    arguments = parser.parse_args()
    if arguments.command == "collect":
        json.dump(collect(arguments.pause), sys.stdout, indent=1)
        print()
    else:
        report(arguments.raw, arguments.labels)


if __name__ == "__main__":
    main()
