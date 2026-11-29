#!/usr/bin/env python3
"""
Evaluates the quality of generated company summaries.

Two complementary methods:
  1. Factual accuracy checks (programmatic) — verifies that key facts from the
     source record are correctly reflected in the summary.
  2. LLM-as-judge — rates each summary on a 5-point rubric via Groq.

Usage:
    python evaluate.py --versions v1 v2

Output:
    evaluation/scores.json   — per-company scores for each version
    evaluation/report.md     — human-readable comparison report
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import time
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

DATA_PATH = pathlib.Path("data/companies.jsonl")
SUMMARIES_DIR = pathlib.Path("summaries")
EVAL_DIR = pathlib.Path("evaluation")
JUDGE_CACHE_DIR = pathlib.Path(".cache/judge")
SLEEP_SECONDS = 1.5

JUDGE_MODEL = "openai/gpt-oss-120b"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
SLEEP_SECONDS = 2.5


def _load_api_key() -> str:
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        kf = pathlib.Path(".api_key")
        if kf.exists():
            key = kf.read_text(encoding="utf-8").strip()
    return key


def _call_groq(api_key: str, system: str, user: str) -> str:
    """Call Groq with a hard 25-second timeout, return response text."""
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": JUDGE_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": 300,
        "temperature": 0.1,
    }
    for attempt in range(1, 4):
        try:
            resp = requests.post(GROQ_URL, headers=headers, json=body, timeout=25)
            if resp.status_code == 200:
                return resp.json()["choices"][0]["message"]["content"].strip()
            elif resp.status_code == 429:
                time.sleep(attempt * 15)
                continue
            else:
                return ""
        except Exception:  # noqa: BLE001
            if attempt == 3:
                return ""
            time.sleep(attempt * 8)
    return ""


# ---------------------------------------------------------------------------
# Factual accuracy checks  (programmatic, no LLM)
# ---------------------------------------------------------------------------

def check_facts(company: dict[str, Any], summary: str) -> dict[str, bool]:
    """
    Verify that the summary correctly reflects key facts from the source record.

    Returns a dict of {check_name: passed}.  These checks are intentionally
    conservative: they look for strong signals (like mentioning litigation at all),
    not for exact phrasing, so a True doesn't mean perfect but False is a clear error.
    """
    text = summary.lower()
    p = company["profile"]
    years = sorted(company["financials"]["years"], key=lambda y: y["financialYear"])
    cases = company["litigation"]["cases"]

    checks: dict[str, bool] = {}

    # 1. Industry or nature of business mentioned
    industry_words = p["industry"].lower().split() + p["natureOfBusiness"].lower().split()[:3]
    checks["mentions_industry_or_business"] = any(w in text for w in industry_words if len(w) > 3)

    # 2. State mentioned
    checks["mentions_state"] = p["state"].lower() in text

    # 3. Active status – should not say the company is wound up or struck off
    if p["status"].lower() == "active":
        checks["status_not_misreported"] = "struck off" not in text and "wound up" not in text
    else:
        checks["status_not_misreported"] = p["status"].lower() in text

    # 4. Litigation: if cases exist, summary should mention them
    if cases:
        open_cases = [c for c in cases if c["status"].lower() not in ("settled", "withdrawn", "dismissed")]
        checks["litigation_mentioned"] = any(
            kw in text for kw in ["litigation", "case", "court", "legal", "suit", "claim"]
        )
        # If there are open (unresolved) cases, the summary should acknowledge risk
        if open_cases:
            checks["open_litigation_flagged"] = checks["litigation_mentioned"]
    else:
        # No cases — summary should not invent litigation
        checks["no_false_litigation"] = not any(
            kw in text for kw in ["litigation", "court case", "sued", "lawsuit"]
        )

    # 5. Non-standard audit opinion — must be mentioned if present
    non_standard_years = [
        yd for yd in years
        if yd["audit"]["opinion"].lower() != "unqualified"
    ]
    if non_standard_years:
        checks["non_standard_audit_flagged"] = any(
            kw in text for kw in ["audit", "disclaimer", "qualified", "adverse", "opinion"]
        )

    # 6. Profitability direction — loss-making companies should read as such
    latest = years[-1] if years else None
    if latest:
        pat = latest["statements"].get("profitAfterTax", 0) or 0
        if pat < 0:
            checks["losses_acknowledged"] = any(
                kw in text for kw in ["loss", "losses", "unprofitable", "negative profit",
                                       "not profitable", "operating at a loss"]
            )

    return checks


# ---------------------------------------------------------------------------
# LLM-as-judge scoring
# ---------------------------------------------------------------------------

JUDGE_SYSTEM = (
    "You are evaluating a one-paragraph due-diligence snapshot written about a "
    "Malaysian company. Score the snapshot on each of the five criteria below. "
    "Return ONLY valid JSON, nothing else."
)

RUBRIC = """
Criteria (each scored 0–2):
  completeness : covers what the company does, its financial scale, profitability trend,
                 ownership concentration, and any red flags (or explicitly notes there are none).
  accuracy     : every stated fact is consistent with the source record provided.
                 Deduct for hallucinated figures, wrong trends, or invented litigation.
  conciseness  : fits in 3–5 sentences under 100 words without padding or repetition.
  clarity      : a non-specialist can read and understand it in 15 seconds.
  decision_use : after reading it, the reviewer would know whether to look closer
                 at this company or skip it.

Return this JSON structure (integers 0, 1, or 2 for each score):
{
  "completeness": <int>,
  "accuracy": <int>,
  "conciseness": <int>,
  "clarity": <int>,
  "decision_use": <int>,
  "total": <int>,
  "comment": "<one sentence on the main strength or weakness>"
}
"""


def judge_summary(
    client: genai.Client,
    company: dict[str, Any],
    summary: str,
) -> dict[str, Any]:
    """Ask the LLM to score a single summary against the rubric."""
    p = company["profile"]
    # Give the judge only identity + financials + litigation, not the full raw record
    context = (
        f"Company: {p['companyName']} ({company['registrationNumber']})\n"
        f"Industry: {p['industry']}, {p['state']}\n"
        f"Business: {p['natureOfBusiness']}\n"
    )
    years = sorted(company["financials"]["years"], key=lambda y: y["financialYear"])
    for yd in years:
        s = yd["statements"]
        pat = s.get("profitAfterTax", 0)
        context += (
            f"{yd['financialYear']}: revenue RM {s.get('revenue', 0):,.0f}, "
            f"net profit RM {pat:,.0f}, audit: {yd['audit']['opinion']}\n"
        )
    cases = company["litigation"]["cases"]
    if cases:
        context += f"Litigation: {len(cases)} case(s).\n"
    else:
        context += "Litigation: none.\n"

    prompt = (
        f"{RUBRIC}\n\n"
        f"Source record (ground truth):\n{context}\n\n"
        f"Summary to evaluate:\n{summary}"
    )

    raw = _call_groq(judge, JUDGE_SYSTEM, prompt)

    # Strip markdown code fences if present
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"error": "Could not parse judge response", "raw": raw}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def load_companies() -> dict[str, dict[str, Any]]:
    """Return a dict of {registrationNumber: company} for fast lookup."""
    companies = {}
    for line in DATA_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            c = json.loads(line)
            companies[c["registrationNumber"]] = c
    return companies


def load_summaries(version: str) -> dict[str, str]:
    """Return a dict of {registrationNumber: summary_text}."""
    path = SUMMARIES_DIR / f"{version}.jsonl"
    if not path.exists():
        raise FileNotFoundError(f"No summaries found for version '{version}'. Run summarise.py first.")
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            result[rec["registrationNumber"]] = rec["summary"]
    return result


def run(versions: list[str]) -> None:
    api_key = _load_api_key()
    if not api_key:
        raise EnvironmentError("Set GROQ_API_KEY or put key in .api_key file.")

    judge = api_key  # the key string is passed to _call_groq

    companies = load_companies()
    print(f"Loaded {len(companies)} companies.\n")

    EVAL_DIR.mkdir(exist_ok=True)
    JUDGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    all_scores: dict[str, dict[str, Any]] = {}  # {version: {reg_no: scores}}

    for version in versions:
        print(f"=== Evaluating {version} ===")
        summaries = load_summaries(version)
        cache_path = JUDGE_CACHE_DIR / f"{version}.json"
        judge_cache: dict[str, Any] = {}
        if cache_path.exists():
            judge_cache = json.loads(cache_path.read_text(encoding="utf-8"))

        version_scores: dict[str, Any] = {}

        for reg_no, summary in summaries.items():
            company = companies.get(reg_no)
            if company is None:
                continue

            name = company["profile"]["companyName"][:40]
            print(f"  {reg_no}  {name:<40}", end=" ")

            # Programmatic fact checks (always run, no API cost)
            fact_results = check_facts(company, summary)
            passed = sum(fact_results.values())
            total_checks = len(fact_results)

            # LLM judge (cached)
            if reg_no in judge_cache:
                judge_scores = judge_cache[reg_no]
                print(f"facts {passed}/{total_checks}  judge {judge_scores.get('total', '?')}/10 (cached)")
            else:
                judge_scores = judge_summary(judge, company, summary)
                judge_cache[reg_no] = judge_scores
                cache_path.write_text(json.dumps(judge_cache, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"facts {passed}/{total_checks}  judge {judge_scores.get('total', '?')}/10")
                time.sleep(SLEEP_SECONDS)

            version_scores[reg_no] = {
                "fact_checks": fact_results,
                "fact_score": f"{passed}/{total_checks}",
                "judge": judge_scores,
            }

        all_scores[version] = version_scores
        print()

    # Save raw scores
    scores_path = EVAL_DIR / "scores.json"
    scores_path.write_text(json.dumps(all_scores, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved scores to {scores_path}")

    # Build comparison report
    write_report(all_scores, companies, versions)


def write_report(
    all_scores: dict[str, dict[str, Any]],
    companies: dict[str, dict[str, Any]],
    versions: list[str],
) -> None:
    """Write a Markdown comparison report across all evaluated versions."""
    report_path = EVAL_DIR / "report.md"
    lines: list[str] = ["# Evaluation Report\n"]

    # Per-version summary table
    lines.append("## Score summary\n")
    lines.append("| Version | Avg judge score (/10) | Fact checks passed |")
    lines.append("|---------|----------------------|--------------------|")

    for version in versions:
        scores = all_scores.get(version, {})
        judge_totals = [
            s["judge"]["total"]
            for s in scores.values()
            if isinstance(s.get("judge"), dict) and "total" in s["judge"]
        ]
        fact_scores = [
            (int(s["fact_score"].split("/")[0]), int(s["fact_score"].split("/")[1]))
            for s in scores.values()
            if "fact_score" in s
        ]
        avg_judge = sum(judge_totals) / len(judge_totals) if judge_totals else 0
        total_pass = sum(p for p, _ in fact_scores)
        total_checks = sum(t for _, t in fact_scores)
        lines.append(f"| {version} | {avg_judge:.1f} | {total_pass}/{total_checks} |")

    # Examples: best and worst by judge score
    lines.append("\n## Example summaries\n")
    for version in versions:
        scores = all_scores.get(version, {})
        ranked = sorted(
            [
                (reg_no, s["judge"].get("total", 0), s["judge"].get("comment", ""))
                for reg_no, s in scores.items()
                if isinstance(s.get("judge"), dict) and "total" in s["judge"]
            ],
            key=lambda x: x[1],
            reverse=True,
        )
        lines.append(f"### {version}\n")
        for reg_no, score, comment in ranked[:3]:
            company = companies.get(reg_no, {})
            name = company.get("profile", {}).get("companyName", reg_no)
            lines.append(f"**Score {score}/10 — {name}** ({reg_no})")
            lines.append(f"_{comment}_\n")

    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Saved report to {report_path}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Evaluate generated summaries.")
    parser.add_argument(
        "--versions", nargs="+", default=["v1", "v2"],
        help="Which summary versions to evaluate (default: v1 v2)",
    )
    args = parser.parse_args()
    run(args.versions)
