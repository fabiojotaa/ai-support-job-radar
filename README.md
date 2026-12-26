# ai-support-job-radar

[![CI](https://github.com/fabiojotaa/ai-support-job-radar/actions/workflows/ci.yml/badge.svg)](https://github.com/fabiojotaa/ai-support-job-radar/actions/workflows/ci.yml)

Zero-dependency Python job radar that monitors public ATS APIs (**Ashby**, **Greenhouse**, and **Lever**) across 50+ AI and remote-first tech companies for **Support Operations**, **Product Support**, **AI Support Agents**, and **Support Leadership** roles.

## Why I built this

Most job boards mix local sales/engineering noise with region-locked postings. This radar queries official public ATS feeds directly in parallel, separates roles into two clear tracks, and keeps a lightweight JSON state file so scheduled runs only surface **newly opened** positions.

```text
  Ashby / Greenhouse / Lever APIs (50+ AI & tech boards)
                        │
                        ▼
        Parallel Fetcher (stdlib ThreadPoolExecutor)
                        │
                        ▼
   Role + Salary + Exclusion + Visa/Region Classifier
         ├── Track A: Remote (Global / LATAM / AMER)
         └── Track B: Relocation / Visa-Sponsored Hubs
                        │
                        ▼
       State Diff (seen_jobs.json) → New Roles Only
                        │
                        ▼
      Markdown Digest (EN / PT) + JSON Summary
```

## Features

- **Zero external dependencies:** Pure Python 3.11+ standard library (`urllib`, `concurrent.futures`, `html.parser`, `unittest`).
- **Multi-ATS support:** Ashby (`?includeCompensation=true`), Greenhouse (`?content=true`), and Lever (`?mode=json`).
- **Dual-track classification:**
  - **Track A (Remote):** Surfaces remote-eligible roles in your configured regions while filtering out region-locked postings (e.g., US-only when configured).
  - **Track B (Relocation):** Flags target international hubs and automatically excludes listings that explicitly state no visa sponsorship.
- **Stateful deduplication:** Tracks previously seen postings so weekly GitHub Actions digests contain only new opportunities.
- **Bilingual reports:** Supports `--language en` and `--language pt`.

## Quickstart

```bash
cp config.example.json config.json
# Customize roles, regions, exclusions, and salary floor in config.json

python3 src/radar.py \
  --config config.json \
  --state data/seen_jobs.json \
  --output reports/latest.md \
  --summary-json /tmp/summary.json \
  --language en
```

Run the unit test suite:

```bash
python3 -m unittest discover -s tests -v
```

## Configuration schema (`config.json`)

| Field | Description |
| --- | --- |
| `companies` | List of `{"slug": "...", "ats": "ashby|greenhouse|lever"}` entries. |
| `exclude_companies` | Optional list of company slugs to skip. |
| `min_salary_usd` | Optional minimum annual USD ceiling when a USD salary range is listed (postings with equity are preserved). |
| `role_include` / `role_exclude` | Case-insensitive regex lists matched against job titles. |
| `remote_regions` / `remote_exclude_locations` | Regex rules for Track A remote eligibility. |
| `relocation_hubs` | Regex list of international hubs for Track B. |
| `relocation_require_explicit_sponsorship` | When `true`, only include Track B postings that explicitly mention visa sponsorship or relocation support. |

## Running weekly on GitHub Actions

1. Create a private repository using this engine and add your personal `config.json`.
2. Add a workflow on `schedule: [{ cron: "0 13 * * 1" }]` (Mondays 10:00 AM `America/Sao_Paulo`) that runs `src/radar.py`, commits the updated `data/seen_jobs.json`, and opens an Issue via `gh issue create` whenever `new_count > 0`.

## License

MIT — Copyright (c) 2026 Fábio Fernandes.
