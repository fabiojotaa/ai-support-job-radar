#!/usr/bin/env python3
"""Zero-dependency ATS job radar for AI Support & Operations roles.

Scans public JSON job board APIs across Ashby, Greenhouse, and Lever,
classifies matches into Track A (remote-eligible) and Track B (international
relocation / visa-sponsored hubs), tracks previously seen jobs to surface only
new postings, and renders a Markdown digest plus a machine-readable summary.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html
import json
import re
import sys
import urllib.request
from dataclasses import dataclass, asdict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (compatible; ai-support-job-radar/1.0; "
    "+https://github.com/fabiojotaa/ai-support-job-radar)"
)
DEFAULT_TIMEOUT = 10
DEFAULT_WORKERS = 12


class _HTMLStripper(HTMLParser):
    """Lightweight stdlib HTML-to-text converter."""

    _BREAK_TAGS = {"p", "br", "li", "h1", "h2", "h3", "h4", "div", "tr"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._BREAK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        joined = "".join(self._parts)
        joined = re.sub(r"[ \t]+", " ", joined)
        joined = re.sub(r"\n{2,}", "\n", joined)
        return joined.strip()


def strip_html(raw: str | None) -> str:
    """Convert HTML markup into clean plain text."""
    if not raw:
        return ""
    unescaped = html.unescape(str(raw))
    parser = _HTMLStripper()
    try:
        parser.feed(unescaped)
    except Exception:
        return re.sub(r"<[^>]+>", " ", unescaped).strip()
    return parser.text()


@dataclass
class JobRecord:
    id: str
    company: str
    ats: str
    title: str
    location: str
    is_remote: bool
    workplace_type: str
    department: str
    url: str
    compensation_text: str
    max_salary_usd: int | None
    has_equity: bool
    visa_signal: str
    track: str  # "remote" | "relocation" | ""
    description_plain: str


def _parse_money_token(raw_num: str, suffix: str | None) -> int | None:
    cleaned = raw_num.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if suffix and suffix.lower() == "k":
        val *= 1000
    # Ignore tiny figures ($5, $100 stipends) or absurdly huge funding amounts ($500M)
    int_val = int(round(val))
    if int_val < 15000 or int_val > 600000:
        return None
    return int_val


def extract_compensation(comp_raw: str, desc: str) -> tuple[str, int | None, bool]:
    """Extract readable compensation summary, highest plausible USD annual figure, and equity flag."""
    combined = f"{comp_raw}\n{desc}"
    has_equity = bool(re.search(r"\b(equity|esop|rsu|stock options?|offers equity)\b", combined, re.I))

    summary = comp_raw.strip() if comp_raw else ""
    if summary.startswith("{"):
        summary = ""

    # Look for explicit salary ranges or single USD/EUR amounts
    money_matches = list(
        re.finditer(
            r"([$€£])\s*([\d]{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d+)?)\s*(k|K)?(?:\s*[-–—to]+\s*[$€£]?\s*([\d]{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d+)?)\s*(k|K)?)?",
            f"{summary}\n{desc[:4000]}\n{desc[-3000:]}",
        )
    )
    candidates: list[int] = []
    for m in money_matches:
        cur = m.group(1)
        if cur != "$":
            # Rough conservative check only when USD isn't present
            continue
        hi_raw = m.group(4) or m.group(2)
        hi_suf = m.group(5) or m.group(3)
        parsed = _parse_money_token(hi_raw, hi_suf)
        if parsed:
            candidates.append(parsed)
        if not summary and m.group(0):
            # Capture context to avoid picking funding rounds like "$500M"
            if parsed:
                summary = m.group(0).strip()

    if not summary:
        eur_match = re.search(
            r"€\s*(\d{2,3}(?:,\d{3})*|\d{2,3}(?:\.\d+)?)\s*([kK])?(?:\s*[-–—to]+\s*€?\s*(\d{2,3}(?:,\d{3})*|\d{2,3}(?:\.\d+)?)\s*([kK])?)?",
            f"{comp_raw}\n{desc}",
        )
        if eur_match:
            lo = _parse_money_token(eur_match.group(1), eur_match.group(2))
            hi = _parse_money_token(eur_match.group(3) or eur_match.group(1), eur_match.group(4) or eur_match.group(2))
            if lo or hi:
                summary = eur_match.group(0).strip()

    max_usd = max(candidates) if candidates else None
    if not summary and has_equity:
        summary = "Equity / ESOP"
    elif summary and has_equity and "equity" not in summary.lower() and "esop" not in summary.lower():
        summary = f"{summary} + Equity"

    return summary, max_usd, has_equity


def compile_or(patterns: list[str]) -> re.Pattern[str]:
    if not patterns:
        return re.compile(r"(?!)")  # never matches
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.I)


def classify_job(
    record: JobRecord,
    config: dict[str, Any],
) -> JobRecord | None:
    """Apply role, exclusion, salary, remote (Track A), and relocation (Track B) rules."""
    excluded_cos = {c.lower().strip() for c in config.get("exclude_companies", [])}
    if record.company.lower() in excluded_cos:
        return None

    role_inc = compile_or(config.get("role_include", []))
    role_exc = compile_or(config.get("role_exclude", []))
    if not role_inc.search(record.title):
        return None
    if role_exc.search(record.title):
        return None

    # Salary floor (only reject when a clear USD ceiling exists below min_salary_usd and no equity)
    min_salary = int(config.get("min_salary_usd", 0) or 0)
    if min_salary > 0 and record.max_salary_usd is not None:
        if record.max_salary_usd < min_salary and not record.has_equity:
            return None

    loc_lower = record.location.lower()
    desc_text = record.description_plain

    remote_re = compile_or(config.get("remote_regions", []))
    strict_non_remote_re = compile_or(config.get("remote_exclude_locations", []))
    reloc_hubs_re = compile_or(config.get("relocation_hubs", []))
    no_spon_re = re.compile(
        r"(unable to sponsor|cannot sponsor|no visa sponsorship|do not offer visa sponsorship|"
        r"not able to provide sponsorship|must already have the right to work|does not sponsor)",
        re.I,
    )
    spon_re = re.compile(
        r"(visa sponsorship|we do sponsor visas|sponsor visas|we can sponsor visas|"
        r"relocation package|relocation support|relocation assistance|sponsorship available)",
        re.I,
    )

    if no_spon_re.search(desc_text):
        record.visa_signal = "no_sponsorship"
    elif spon_re.search(desc_text):
        record.visa_signal = "sponsored"
    else:
        record.visa_signal = "unknown"

    # Track A: Remote-eligible in target regions (never US-only unless explicitly allowed)
    has_target_region = bool(remote_re.search(loc_lower))
    is_us_only = bool(strict_non_remote_re.search(loc_lower)) and not re.search(
        r"(brazil|brasil|latam|latin america|worldwide|anywhere|global|everywhere)",
        loc_lower,
        re.I,
    )
    if has_target_region and not is_us_only:
        record.track = "remote"
        return record

    # Track B: Relocation hubs with sponsorship (or unknown visa status in global hubs)
    if reloc_hubs_re.search(loc_lower):
        if record.visa_signal == "no_sponsorship":
            return None
        require_explicit_visa = bool(config.get("relocation_require_explicit_sponsorship", False))
        if require_explicit_visa and record.visa_signal != "sponsored":
            return None
        record.track = "relocation"
        return record

    return None


def _http_get_json(url: str, timeout: int = DEFAULT_TIMEOUT) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            return None
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _build_record(
    company: str,
    ats: str,
    raw_id: str,
    title: str,
    location: str,
    is_remote: bool,
    workplace_type: str,
    department: str,
    url: str,
    comp_raw: str,
    desc: str,
) -> JobRecord:
    comp_text, max_usd, has_equity = extract_compensation(comp_raw, desc)
    job_key = f"{ats}:{company}:{raw_id}"
    return JobRecord(
        id=job_key,
        company=company,
        ats=ats,
        title=title.strip(),
        location=location.strip(),
        is_remote=is_remote,
        workplace_type=workplace_type.strip(),
        department=department.strip(),
        url=url.strip(),
        compensation_text=comp_text,
        max_salary_usd=max_usd,
        has_equity=has_equity,
        visa_signal="unknown",
        track="",
        description_plain=desc[:9000],
    )


def fetch_board(entry: dict[str, str]) -> tuple[str, str, bool, int, list[JobRecord]]:
    slug = entry["slug"].strip()
    ats = entry["ats"].strip().lower()
    records: list[JobRecord] = []

    try:
        if ats == "ashby":
            data = _http_get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
            raw_jobs = data.get("jobs", []) if isinstance(data, dict) else []
            for j in raw_jobs:
                sec = [
                    sl.get("location", "") if isinstance(sl, dict) else str(sl)
                    for sl in (j.get("secondaryLocations") or [])
                ]
                loc_parts = [p for p in [j.get("location") or ""] + sec if p]
                comp_obj = j.get("compensation")
                comp_str = ""
                if isinstance(comp_obj, dict):
                    comp_str = (
                        comp_obj.get("compensationTierSummary")
                        or comp_obj.get("summary")
                        or comp_obj.get("scrapeableCompensationSalarySummary")
                        or ""
                    )
                desc = j.get("descriptionPlain") or strip_html(j.get("descriptionHtml"))
                records.append(
                    _build_record(
                        company=slug,
                        ats="ashby",
                        raw_id=str(j.get("id") or j.get("jobUrl") or ""),
                        title=j.get("title") or "",
                        location=" | ".join(dict.fromkeys(loc_parts)),
                        is_remote=bool(j.get("isRemote")),
                        workplace_type=str(j.get("workplaceType") or ""),
                        department=str(j.get("department") or j.get("team") or ""),
                        url=str(j.get("jobUrl") or j.get("applyUrl") or ""),
                        comp_raw=str(comp_str),
                        desc=desc,
                    )
                )
            return slug, ats, True, len(raw_jobs), records

        if ats == "greenhouse":
            data = _http_get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
            raw_jobs = data.get("jobs", []) if isinstance(data, dict) else []
            for j in raw_jobs:
                loc = (j.get("location") or {}).get("name") or ""
                offices = [
                    o.get("name", "") for o in (j.get("offices") or []) if isinstance(o, dict) and o.get("name")
                ]
                loc_parts = [p for p in [loc] + offices if p]
                depts = ", ".join(
                    d.get("name", "") for d in (j.get("departments") or []) if isinstance(d, dict) and d.get("name")
                )
                records.append(
                    _build_record(
                        company=slug,
                        ats="greenhouse",
                        raw_id=str(j.get("id") or j.get("absolute_url") or ""),
                        title=j.get("title") or "",
                        location=" | ".join(dict.fromkeys(loc_parts)),
                        is_remote="remote" in loc.lower(),
                        workplace_type="Remote" if "remote" in loc.lower() else "",
                        department=depts,
                        url=str(j.get("absolute_url") or ""),
                        comp_raw="",
                        desc=strip_html(j.get("content")),
                    )
                )
            return slug, ats, True, len(raw_jobs), records

        if ats == "lever":
            data = _http_get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
            raw_jobs = data if isinstance(data, list) else []
            for j in raw_jobs:
                cats = j.get("categories") or {}
                loc = cats.get("location") or ""
                all_locs = cats.get("allLocations") or []
                loc_parts = [p for p in [loc] + list(all_locs) if p]
                wtype = str(j.get("workplaceType") or "")
                sr = j.get("salaryRange")
                comp_str = ""
                if isinstance(sr, dict) and (sr.get("min") or sr.get("max")):
                    cur = sr.get("currency", "USD")
                    iv = sr.get("interval", "")
                    comp_str = f"{cur} {sr.get('min')}–{sr.get('max')} ({iv})"
                desc_parts = [j.get("descriptionPlain") or strip_html(j.get("description"))]
                for lst in (j.get("lists") or []):
                    desc_parts.append((lst.get("text") or "") + "\n" + strip_html(lst.get("content")))
                if j.get("additionalPlain"):
                    desc_parts.append(str(j.get("additionalPlain")))
                records.append(
                    _build_record(
                        company=slug,
                        ats="lever",
                        raw_id=str(j.get("id") or j.get("hostedUrl") or ""),
                        title=j.get("text") or "",
                        location=" | ".join(dict.fromkeys(loc_parts)),
                        is_remote=("remote" in wtype.lower() or "remote" in loc.lower()),
                        workplace_type=wtype,
                        department=str(cats.get("team") or cats.get("department") or ""),
                        url=str(j.get("hostedUrl") or j.get("applyUrl") or ""),
                        comp_raw=comp_str,
                        desc="\n".join(desc_parts),
                    )
                )
            return slug, ats, True, len(raw_jobs), records

    except Exception:
        return slug, ats, False, 0, []

    return slug, ats, False, 0, []


def diff_seen(
    matched: list[JobRecord],
    state_path: Path | None,
) -> tuple[list[JobRecord], dict[str, Any]]:
    """Return jobs not previously seen and the updated state dictionary."""
    seen: dict[str, Any] = {}
    if state_path and state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("seen"), dict):
                seen = loaded["seen"]
        except Exception:
            seen = {}

    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_jobs: list[JobRecord] = []
    for rec in matched:
        if rec.id not in seen:
            new_jobs.append(rec)
            seen[rec.id] = {
                "company": rec.company,
                "title": rec.title,
                "url": rec.url,
                "track": rec.track,
                "first_seen": now_iso,
            }

    return new_jobs, {"updated_at": now_iso, "seen": seen}


def render_markdown(
    *,
    new_jobs: list[JobRecord],
    all_matched: list[JobRecord],
    active_boards: int,
    total_raw: int,
    language: str = "en",
) -> str:
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    is_pt = language == "pt"

    remote_new = sorted(
        [j for j in new_jobs if j.track == "remote"],
        key=lambda x: (x.company, x.title),
    )
    reloc_new = sorted(
        [j for j in new_jobs if j.track == "relocation"],
        key=lambda x: (x.visa_signal != "sponsored", x.company, x.title),
    )

    lines: list[str] = []
    if is_pt:
        lines.append(f"# Radar Semanal — Vagas de AI Support & Operations ({today})")
        lines.append("")
        lines.append(
            f"- **Boards ativos escaneados:** {active_boards} | "
            f"**Total de vagas abertas:** {total_raw} | "
            f"**Total compatível:** {len(all_matched)} | "
            f"**Novas nesta rodada:** {len(new_jobs)}"
        )
    else:
        lines.append(f"# Weekly AI Support & Operations Job Radar ({today})")
        lines.append("")
        lines.append(
            f"- **Active boards scanned:** {active_boards} | "
            f"**Total open roles:** {total_raw} | "
            f"**Total matching roles:** {len(all_matched)} | "
            f"**New this run:** {len(new_jobs)}"
        )
    lines.append("")

    def _section(title: str, items: list[JobRecord]) -> None:
        lines.append(f"## {title} ({len(items)})")
        lines.append("")
        if not items:
            lines.append("_Nenhuma vaga nova nesta rodada._" if is_pt else "_No new roles in this run._")
            lines.append("")
            return
        for j in items:
            comp = j.compensation_text or ("Não divulgado" if is_pt else "Not listed")
            if j.track == "relocation":
                visa = (
                    ("Visto patrocinado mencionado" if j.visa_signal == "sponsored" else "Confirmar visto")
                    if is_pt
                    else ("Visa sponsorship mentioned" if j.visa_signal == "sponsored" else "Verify visa")
                )
                extra = f" | **Visa:** {visa}"
            else:
                extra = ""
            lines.append(f"- **[{j.company.upper()} — {j.title}]({j.url})**")
            lines.append(f"  - {'Local' if is_pt else 'Location'}: `{j.location or 'Remote'}` | Comp: `{comp}`{extra}")
        lines.append("")

    if is_pt:
        _section("Trilho A — Remoto (Brasil / LATAM / Global / AMER)", remote_new)
        _section("Trilho B — Europa & Hubs Globais (Relocation / Visto)", reloc_new)
    else:
        _section("Track A — Remote (Global / LATAM / Americas)", remote_new)
        _section("Track B — Relocation / Visa-Sponsored Hubs", reloc_new)

    return "\n".join(lines).strip() + "\n"


def run_radar(
    config: dict[str, Any],
    state_path: Path | None = None,
    output_path: Path | None = None,
    summary_json_path: Path | None = None,
    language: str = "en",
    workers: int = DEFAULT_WORKERS,
) -> dict[str, Any]:
    companies = config.get("companies", [])
    active_boards = 0
    total_raw = 0
    seen_urls: set[str] = set()
    matched: list[JobRecord] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for _slug, _ats, ok, count, recs in pool.map(fetch_board, companies):
            if not ok:
                continue
            active_boards += 1
            total_raw += count
            for rec in recs:
                if rec.url and rec.url in seen_urls:
                    continue
                filtered = classify_job(rec, config)
                if filtered is not None:
                    if filtered.url:
                        seen_urls.add(filtered.url)
                    matched.append(filtered)

    new_jobs, new_state = diff_seen(matched, state_path)
    markdown = render_markdown(
        new_jobs=new_jobs,
        all_matched=matched,
        active_boards=active_boards,
        total_raw=total_raw,
        language=language,
    )

    if state_path:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(new_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8")

    summary = {
        "active_boards": active_boards,
        "total_raw_jobs": total_raw,
        "matched_count": len(matched),
        "new_count": len(new_jobs),
        "remote_new_count": sum(1 for j in new_jobs if j.track == "remote"),
        "relocation_new_count": sum(1 for j in new_jobs if j.track == "relocation"),
        "new_jobs": [
            {k: v for k, v in asdict(j).items() if k != "description_plain"}
            for j in new_jobs
        ],
    }

    if summary_json_path:
        summary_json_path.parent.mkdir(parents=True, exist_ok=True)
        summary_json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan public ATS boards for AI Support & Operations roles.")
    parser.add_argument("--config", required=True, type=Path, help="Path to JSON configuration file.")
    parser.add_argument("--state", type=Path, default=None, help="Path to seen-jobs JSON state file.")
    parser.add_argument("--output", type=Path, default=None, help="Path to write Markdown digest.")
    parser.add_argument("--summary-json", type=Path, default=None, help="Path to write JSON summary.")
    parser.add_argument("--language", choices=["en", "pt"], default="en", help="Report language.")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Parallel HTTP workers.")
    args = parser.parse_args(argv)

    config = json.loads(args.config.read_text(encoding="utf-8"))
    summary = run_radar(
        config=config,
        state_path=args.state,
        output_path=args.output,
        summary_json_path=args.summary_json,
        language=args.language,
        workers=args.workers,
    )
    print(
        f"Scanned {summary['active_boards']} boards ({summary['total_raw_jobs']} open jobs) -> "
        f"{summary['matched_count']} matches ({summary['new_count']} new)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
