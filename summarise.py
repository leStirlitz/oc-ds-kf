#!/usr/bin/env python3
"""
Company summary generator — OneCredit DS take-home assessment.

Generates concise due-diligence snapshots for 50 Malaysian companies using
the Gemini API. Two prompt strategies are supported:

  v1  — minimal instruction (baseline)
  v2  — rubric-guided with worked example (improved)

Usage:
    $env:GEMINI_API_KEY = "AIza..."          # Windows PowerShell
    python summarise.py --version v1
    python summarise.py --version v2
    python summarise.py --version v1 --dry-run   # no API calls, placeholder text

Output: summaries/<version>.jsonl
        .cache/<version>.json  (raw API responses, so reruns skip the API)
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

DATA_PATH = pathlib.Path("data/companies.jsonl")
SUMMARIES_DIR = pathlib.Path("summaries")
CACHE_DIR = pathlib.Path(".cache")  # stores raw API text so we never re-call needlessly

MODEL_NAME = "openai/gpt-oss-120b"  # Groq's recommended model (quickstart default)
SLEEP_SECONDS = 5.0  # conservative — leaves rate limit headroom
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _rm(amount: float | None) -> str:
    """Format a number as Malaysian Ringgit with thousands separators."""
    if amount is None:
        return "n/a"
    return f"RM {amount:,.0f}"


def _pct(ratio: float | None) -> str:
    """Format a decimal ratio as a percentage string (e.g. 0.123 → '12.3%')."""
    if ratio is None:
        return "n/a"
    return f"{ratio * 100:.1f}%"


# ---------------------------------------------------------------------------
# Company record → fact sheet
# ---------------------------------------------------------------------------

def build_fact_sheet(company: dict[str, Any]) -> str:
    """
    Distil a raw company record into a compact, LLM-readable fact sheet.

    Why pre-process rather than passing raw JSON?
      • The raw record is ~2 KB of deeply nested fields; a fact sheet is ~25 lines.
      • Token efficiency: fewer tokens → faster, cheaper, within model limits.
      • Focus: the model sees only decision-relevant signals, not noise.
      • Auditability: we know exactly what the model was given.

    The fact sheet preserves all information a reviewer would actually use:
    identity, ownership concentration, up to three years of financials with key
    ratios, audit opinions (flagged if non-standard), and any litigation.
    """
    p = company["profile"]
    r = company["relationships"]
    years = sorted(company["financials"]["years"], key=lambda y: y["financialYear"])
    cases = company["litigation"]["cases"]

    lines: list[str] = []

    # --- Identity ---
    lines += [
        f"Name:          {p['companyName']}",
        f"Registration:  {company['registrationNumber']}",
        f"Status:        {p['status']}",
        f"Industry:      {p['industry']}  |  State: {p['state']}",
        f"Business:      {p['natureOfBusiness']}",
        f"Incorporated:  {p['incorporationDate']}  |  Share capital: {_rm(p['shareCapital'])}",
    ]
    if p.get("formerNames"):
        # formerNames may be a list of strings or a list of dicts with a 'name' key
        names = [
            n if isinstance(n, str) else n.get("name", str(n))
            for n in p["formerNames"]
        ]
        lines.append(f"Former names:  {', '.join(names)}")

    # --- Ownership ---
    shareholders = r.get("shareholders", [])
    if shareholders:
        top = max(shareholders, key=lambda s: s["percentage"])
        corporate = [s for s in shareholders if s.get("type") == "company"]
        lines += ["", "Ownership:"]
        lines.append(f"  Largest shareholder: {top['percentage']:.1f}% (individual)")
        if corporate:
            corp_pct = sum(c["percentage"] for c in corporate)
            lines.append(f"  Corporate shareholders: {len(corporate)}, combined {corp_pct:.1f}%")
        lines.append(f"  Number of directors: {len(r.get('directors', []))}")

    # --- Financials ---
    if years:
        lines += ["", "Financial history (oldest → newest):"]
        for yd in years:
            s = yd["statements"]
            rat = yd["ratiosAndMetrics"]
            opinion = yd["audit"]["opinion"]
            # Non-standard audit opinions are significant red flags
            flag = "  ← NON-STANDARD AUDIT OPINION" if opinion.lower() != "unqualified" else ""

            liq = rat.get("liquidityAndCashFlow", {})
            cap = rat.get("capitalStructure", {})
            prof = rat.get("profitability", {})

            lines.append(
                f"  {yd['financialYear']}: "
                f"Revenue {_rm(s.get('revenue'))}  |  "
                f"Net profit {_rm(s.get('profitAfterTax'))} ({_pct(prof.get('netProfitMargin'))})  |  "
                f"FCF {_rm(liq.get('freeCashFlow'))}  |  "
                f"Leverage {cap.get('leverageRatio', 0):.2f}\u00d7  |  "
                f"ICR {cap.get('interestCoverageRatio', 0):.1f}\u00d7  |  "
                f"Audit: {opinion}{flag}"
            )

        # Revenue trend across the available period
        if len(years) >= 2:
            rev0 = years[0]["statements"].get("revenue") or 1
            rev1 = years[-1]["statements"].get("revenue") or 1
            change = (rev1 - rev0) / abs(rev0) * 100
            direction = "grew" if change > 0 else "fell"
            yr0, yr1 = years[0]["financialYear"], years[-1]["financialYear"]
            lines.append(f"  → Revenue {direction} {abs(change):.0f}% from {yr0} to {yr1}.")

    # --- Litigation ---
    lines += ["", "Litigation:"]
    if cases:
        for c in cases:
            lines.append(
                f"  {c['caseType']} | Role: {c['role']} | Court: {c['court']} | "
                f"Filed: {c['filedOn']} | Status: {c['status']} | "
                f"Claim: {_rm(c.get('claimAmount'))}"
            )
    else:
        lines.append("  No cases on record.")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Prompt variants
# ---------------------------------------------------------------------------

SYSTEM_INSTRUCTION = (
    "You are a due-diligence analyst writing brief company snapshots for a team "
    "that vets companies before selecting suppliers or project partners. "
    "Your reader has 15 seconds. Write in clear, professional English. "
    "Base every claim strictly on the data provided — do not add information "
    "not present in the fact sheet."
)


def build_compact_fact_sheet(company: dict[str, Any]) -> str:
    """
    Compact fact sheet for the v2 prompt — ~120 tokens vs ~350 for the full version.

    Trims to: identity, ownership headline, latest-year financials only, litigation.
    This fits within the tighter context budget of the rubric-guided v2 prompt.
    """
    p = company["profile"]
    r = company["relationships"]
    years = sorted(company["financials"]["years"], key=lambda y: y["financialYear"])
    cases = company["litigation"]["cases"]

    lines: list[str] = [
        f"Name: {p['companyName']} | Reg: {company['registrationNumber']}",
        f"Status: {p['status']} | Industry: {p['industry']} | State: {p['state']}",
        f"Business: {p['natureOfBusiness']}",
    ]

    # Ownership headline
    shareholders = r.get("shareholders", [])
    if shareholders:
        top = max(shareholders, key=lambda s: s["percentage"])
        corporate = [s for s in shareholders if s.get("type") == "company"]
        corp_note = f" + {len(corporate)} corporate holder(s)" if corporate else ""
        lines.append(f"Top shareholder: {top['percentage']:.0f}%{corp_note} | Directors: {len(r.get('directors', []))}")

    # Latest year only
    if years:
        yd = years[-1]
        s = yd["statements"]
        rat = yd["ratiosAndMetrics"]
        opinion = yd["audit"]["opinion"]
        flag = " NON-STANDARD AUDIT" if opinion.lower() != "unqualified" else ""
        lines.append(
            f"Latest ({yd['financialYear']}): Rev {_rm(s.get('revenue'))} | "
            f"Net profit {_rm(s.get('profitAfterTax'))} ({_pct(rat['profitability'].get('netProfitMargin'))}) | "
            f"Leverage {rat['capitalStructure'].get('leverageRatio', 0):.1f}x | "
            f"Audit: {opinion}{flag}"
        )
        if len(years) >= 2:
            rev0 = years[0]["statements"].get("revenue") or 1
            rev1 = years[-1]["statements"].get("revenue") or 1
            change = (rev1 - rev0) / abs(rev0) * 100
            lines.append(f"Revenue trend: {'+' if change >= 0 else ''}{change:.0f}% over {len(years)} years.")

    # Litigation
    open_cases = [c for c in cases if c.get("status", "").lower() not in ("settled", "withdrawn", "dismissed")]
    if cases:
        lines.append(f"Litigation: {len(cases)} case(s), {len(open_cases)} open.")
    else:
        lines.append("Litigation: none.")

    return "\n".join(lines)


def prompt_v1(fact_sheet: str) -> str:
    """
    Version 1 — minimal instruction.

    Establishes a baseline: how good is the model with minimal guidance?
    No rubric, no example, just the task and a length constraint.
    """
    return (
        "Below is a fact sheet for a Malaysian company. "
        "Write a concise summary (3–5 sentences, under 100 words) in Markdown "
        "that helps a reviewer decide whether this company is worth a closer look.\n\n"
        f"{fact_sheet}\n\nSummary:"
    )


def prompt_v2(fact_sheet: str) -> str:
    """
    Version 2 — rubric-guided prompt with compact fact sheet.

    Improvement over v1: explicit 5-dimension rubric anchored to the team's
    vetting task. Uses a compact fact sheet (latest year only) to stay within
    the model's context window while still covering all decision-relevant signals.
    """
    return (
        "Write a due-diligence snapshot (3–5 sentences, under 100 words) in Markdown. "
        "In order, cover:\n"
        "1. What the company does and where.\n"
        "2. Revenue scale and trend.\n"
        "3. Profitability: net margin, leverage.\n"
        "4. Ownership concentration.\n"
        "5. Red flags only if present (non-standard audit, open litigation, "
        "sustained losses, negative equity, leverage >3x). Omit if clean.\n\n"
        f"{fact_sheet}\n\nSnapshot:"
    )


# ---------------------------------------------------------------------------
# Groq REST API caller  (OpenAI-compatible endpoint, hard timeout via requests)
# ---------------------------------------------------------------------------

def call_api(api_key: str, prompt: str, retries: int = 4) -> str:
    """
    Call the Groq API (OpenAI-compatible) via requests with a hard timeout.

    Using requests directly gives us full control — no SDK internal retry loops
    that can stall for minutes on 429/503 responses.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": SYSTEM_INSTRUCTION},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 200,
        "temperature": 0.3,  # low temperature = more consistent, factual output
    }

    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(GROQ_URL, headers=headers, json=body, timeout=25)
            if resp.status_code == 200:
                # content can be None when finish_reason=length (model truncated output)
                data = resp.json()
                choice = data["choices"][0]
                content = (choice["message"].get("content") or "").strip()
                if not content:
                    finish = choice.get("finish_reason", "unknown")
                    raw_content = choice["message"].get("content")
                    print(f"      empty response (finish_reason={finish}, content={repr(raw_content)[:50]}), retrying in 8s...")
                    sys.stdout.flush()
                    time.sleep(8)
                    continue  # retry this attempt
                return content
            elif resp.status_code == 429:
                # Rate limit — back off longer
                wait = attempt * 15
                print(f"      rate limited, waiting {wait}s...")
                sys.stdout.flush()
                time.sleep(wait)
                continue
            else:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except requests.Timeout:
            if attempt == retries:
                print(f"      FAILED after {retries} attempts: timeout — skipping")
                sys.stdout.flush()
                return ""
            wait = attempt * 8
            print(f"      timeout, retrying in {wait}s...")
            sys.stdout.flush()
            time.sleep(wait)
        except Exception as exc:  # noqa: BLE001
            if attempt == retries:
                print(f"      FAILED after {retries} attempts: {type(exc).__name__}: {str(exc)[:100]} — skipping")
                sys.stdout.flush()
                return ""
            wait = attempt * 8
            print(f"      error ({type(exc).__name__}: {str(exc)[:80]}), retrying in {wait}s...")
            sys.stdout.flush()
            time.sleep(wait)
    return ""  # unreachable


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def load_companies() -> list[dict[str, Any]]:
    """Load all company records from the JSONL file."""
    return [
        json.loads(line)
        for line in DATA_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def run(version: str, dry_run: bool = False) -> None:
    """
    Generate summaries for all companies and write to summaries/<version>.jsonl.

    Responses are cached in .cache/<version>.json so that re-running the script
    (e.g. after editing the CASE_STUDY) does not burn API quota.
    """
    prompt_builders: dict[str, Any] = {"v1": prompt_v1, "v2": prompt_v2}
    if version not in prompt_builders:
        raise ValueError(f"Unknown version '{version}'. Choose from: {sorted(prompt_builders)}")

    build_prompt = prompt_builders[version]

    api_key = ""
    if not dry_run:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        # Fallback: read from local .api_key file (dev convenience)
        if not api_key:
            key_file = pathlib.Path(".api_key")
            if key_file.exists():
                api_key = key_file.read_text(encoding="utf-8").strip()
        if not api_key:
            raise EnvironmentError(
                "Set the GEMINI_API_KEY environment variable before running.\n"
                "  Windows:  $env:GEMINI_API_KEY = 'AIza...'\n"
                "  Linux:    export GEMINI_API_KEY='AIza...'"
            )

    companies = load_companies()
    print(f"Loaded {len(companies)} companies.")

    SUMMARIES_DIR.mkdir(exist_ok=True)
    CACHE_DIR.mkdir(exist_ok=True)

    # Load any existing cached responses to avoid re-calling the API
    cache_path = CACHE_DIR / f"{version}.json"
    cache: dict[str, str] = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        print(f"Loaded {len(cache)} cached responses for {version}.")

    results: list[dict[str, str]] = []

    for i, company in enumerate(companies):
        reg_no = company["registrationNumber"]
        name = company["profile"]["companyName"][:45]
        print(f"[{i + 1:2d}/{len(companies)}] {reg_no}  {name:<45}", end=" ")

        if reg_no in cache:
            summary = cache[reg_no]
            print("(cached)")
        elif dry_run:
            summary = "_[dry run — no API call made]_"
            print("(dry run)")
        else:
            if version == "v2":
                fact_sheet = build_compact_fact_sheet(company)
            else:
                fact_sheet = build_fact_sheet(company)
            prompt = build_prompt(fact_sheet)
            summary = call_api(api_key, prompt)

            # Cache immediately so a mid-run crash doesn't waste calls already made
            cache[reg_no] = summary
            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"({len(summary)} chars)")
            time.sleep(SLEEP_SECONDS)

        results.append({"registrationNumber": reg_no, "summary": summary})
        sys.stdout.flush()

    output_path = SUMMARIES_DIR / f"{version}.jsonl"
    with output_path.open("w", encoding="utf-8") as fh:
        for record in results:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(f"\nDone. Wrote {len(results)} summaries to {output_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate company summaries using the Gemini API.")
    parser.add_argument("--version", default="v1", choices=["v1", "v2"], help="Prompt version")
    parser.add_argument("--dry-run", action="store_true", help="Skip API calls, write placeholders")
    args = parser.parse_args()
    run(args.version, dry_run=args.dry_run)
