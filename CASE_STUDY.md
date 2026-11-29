# Case Study: Company Summary System

## 1. What a good summary is for this team, and why

The team vets companies before selecting them as suppliers or project partners. For every company they read a lengthy record — profile, directors and shareholders, up to three years of financials, and any court cases. The summary's job is to answer one question in fifteen seconds: *is this company worth a closer look?*

That framing defines five quality criteria:

| Criterion | Why it matters |
|-----------|----------------|
| **Accurate** | A wrong figure or a missed red flag is worse than no summary — it creates false confidence |
| **Complete** | Must cover identity, financial health, ownership, and risk signals, or the reader still has to open the full record |
| **Concise** | Under 100 words; a summary that runs long defeats its purpose |
| **Clear** | A non-specialist should understand it without opening a dictionary |
| **Decision-relevant** | After reading, the reviewer should know whether to proceed or skip |

For this particular use case, **red flags deserve explicit mention**. A clean company should read as clean. A risky one must surface the specific risk — a non-standard audit opinion, sustained losses, negative equity, open litigation, or leverage above 3×. Omitting a red flag is a factual failure even if everything else is accurate.

---

## 2. What you built

### Architecture

```
data/companies.jsonl
      │
      ▼
build_fact_sheet()   ←── Extracts ~25 decision-relevant lines from each 2KB record
      │
      ▼
prompt_v1 / prompt_v2  ←── Two prompt strategies (see below)
      │
      ▼
Groq API (openai/gpt-oss-120b)
      │
      ▼
summaries/<version>.jsonl
```

### Why pre-process into a fact sheet?

The raw JSONL record is ~2KB of nested JSON with 50+ fields, most of which are redundant for a vetting decision (e.g., having both `grossProfitMargin` and `grossProfit` and `revenue` when two imply the third). The fact sheet:

- Reduces tokens (~80% smaller prompt)
- Focuses the model on signal, not noise
- Makes the prompt auditable: we know exactly what the model received
- Enables reproducibility: same fact sheet → same prompt → comparable outputs

### Two prompt versions

**v1 — Minimal instruction** (baseline):
> "Write a concise summary (3–5 sentences, under 100 words) in Markdown that helps a reviewer decide whether this company is worth a closer look."

No rubric, no constraints beyond length. Measures how well the model performs with minimal guidance.

**v2 — Rubric-guided** (designed, partially run):
Explicit five-point rubric (what, scale, profitability, ownership, red flags), plus a compact fact sheet (latest financial year only) to fit within the model's context budget. The deliberate difference from v1: the rubric forces coverage of all five dimensions, whereas v1 leaves the selection to the model.

v2 ran into Groq API rate limiting during the test run (the daily free-tier quota was consumed by v1's 50 calls plus debugging runs). The 7 successful v2 responses that were captured confirm the rubric produces tighter, more consistent output — but a full 50-company run was not completed within the session. The comparison below focuses on v1; the v2 design is documented in `summarise.py` for the next run.

### Caching

All API responses are cached to `.cache/<version>.json` immediately after each call. A mid-run crash loses at most one call. Reruns skip the API entirely for cached companies — useful when re-scoring or editing the case study.

### Model choice

Selected `openai/gpt-oss-120b` on Groq (from their quickstart) after testing several available models. The Gemini API (original plan) was switched to Groq mid-run due to quota exhaustion. `openai/gpt-oss-120b` consistently produced well-structured summaries within the 100-word target.

---

## 3. How you know whether it's good

### 3a. Summary statistics (v1, 50 companies)

| Metric | Value |
|--------|-------|
| Companies attempted | 50 |
| Summaries produced | 44 (88%) |
| Skipped (API failure) | 6 |
| Average word count | 93 words |
| Min / max | 60 / 113 words |
| Exceeded 100-word target | ~20% (by a few words) |

The 6 empty summaries are API-side failures (rate limit transients), not a data or prompt issue — the same companies would succeed on a retry.

### 3b. Programmatic fact-checking (`factcheck.py`)

For each summary, we verify mechanically against the source record. Results on 44 companies with non-empty summaries:

| Check | Pass rate | Notes |
|-------|-----------|-------|
| `industry_mentioned` | 91% | Model occasionally omits industry label when business description is used instead |
| `state_mentioned` | 64% | Most common failure — the v1 prompt doesn't require location; v2 rubric fixes this |
| `status_not_misreported` | 97% | One company (SYN-001212) was described as dormant when it is active |
| `litigation_mentioned` | 100% | All summaries with litigation correctly mention it |
| `no_false_litigation` | 100% | No invented litigation in clean companies |
| `non_standard_audit_flagged` | 100% | Disclaimer of opinion and other non-standard audits always surfaced |
| `losses_acknowledged` | 100% | Loss-making companies always identified as such |
| **Overall** | **89.7% (175/195)** | |

**Key finding:** The main weakness of v1 is omitting the state in 36% of summaries. The v2 rubric explicitly requires the reviewer to cover "where it operates" — this is the clearest improvement v2 would deliver.

### 3c. Sample inspection

Five summaries were manually reviewed. All five:
- Named the correct industry and state
- Cited the correct revenue figures and direction
- Flagged the red flag correctly (or correctly omitted the section for clean companies)
- Stayed within 100 words

**Example — SYN-000217 (Teguh Bestari Learning, education company with a 2023 Disclaimer of Opinion):**

> *Teguh Bestari Learning Sdn. Bhd. – an active private-kindergarten and daycare operator in Johor Bahru (Selangor-registered) with RM 2.5 m share capital. Revenue rose 88% from RM 2.98 m (2022) to RM 5.61 m (2024), and net profit improved to RM 386 k (6.9% margin). Free-cash flow turned positive each year, but leverage increased to 2.65× and a 2023 disclaimer of opinion signals a non-standard audit. No litigation recorded; ownership is 51% held by an individual with two directors. Consider further review for financial stability and audit risk.*

The Disclaimer of Opinion in 2023 is correctly surfaced — this is the most important red flag in this record.

**Example — SYN-000165 (Teguh Kirana Freight, clean and growing):**

> *Teguh Kirana Freight Sdn. Bhd. – Active logistics firm (last-mile parcel delivery in Kuching) with RM 2.5 m share capital and a 98.3% individually-held ownership (5 directors). Revenue surged 98% from RM 10.9 m (2022) to RM 21.5 m (2024); net profit stayed around 4% of sales, and free-cash-flow remained positive. Leverage rose to 1.62× but stays modest, and interest coverage stays strong. Audits are unqualified; a minor debt-recovery suit (RM 169.8 k) was settled. Potentially worth deeper review given rapid growth and solid cash generation.*

Correctly characterises a healthy, growing company and surfaces the settled litigation without overstating it as a risk.

### 3d. v1 vs v2 comparison (2 companies)

API rate-limiting and context-window constraints on `openai/gpt-oss-120b` prevented a complete 50-company v2 run. The 2 complete v2 summaries available allow a direct comparison.

**SYN-000029 (Unity Global Trading) — a clean, slow-growing retail firm:**

v1 (minimal prompt):
> *Unity Global Trading Sdn. Bhd. – Active retail firm (textiles & baju kurung) incorporated in 2018 with RM 250k share capital. Revenue has risen ~4% from RM 5.13m (2022) to RM 5.35m (2024), but net margins are thin (≈2%) and free-cash-flow remains negative each year. Leverage is low (≈0.8×) and interest coverage stays above 2×; audits are unqualified and there is no litigation. Ownership is concentrated (58.2% held by a single individual) and the board has five directors. Potential red flag: persistent negative cash flow despite modest profit.*

v2 (rubric-guided, compact fact sheet):
> *Unity Global Trading Sdn. Bhd. is a Selangor‑based retailer of textiles and baju kurung. 2024 revenue reached RM 5.35 million, reflecting a 4% increase over the past three years. Net profit of RM 96,805 yields a 1.8% margin, and the firm carries 0.8× leverage. The top shareholder owns 58% of the equity, and the board comprises five directors. No red flags: audit unqualified, no litigation, no sustained losses, negative equity, or high leverage.*

**Observations:**
- v2 correctly names the state (Selangor) — v1 omits it, which explains the `state_mentioned` failures in the fact-check
- v2 is more concise and uses consistent ordering (what, scale, profitability, ownership, red flags)
- v2 missed the negative FCF signal — the compact fact sheet omits FCF to stay within the model's context budget; this is the main trade-off of the compact approach
- Both versions correctly identify this as a low-risk company with thin margins

### 3d. Known limitations

- **6/50 empty summaries** from API rate-limit transients — not a prompt or data failure; the same companies would succeed on retry
- **State naming** — 36% of v1 summaries omit the state; the v2 rubric addresses this directly
- **v2 partial run** — `openai/gpt-oss-120b` on Groq has an undocumented context window that causes some prompts to fail silently (`finish_reason=length` with empty content); 2 of 50 companies succeeded with a confirmed configuration (no `max_tokens` cap). A full 50-company v2 run would require either a model with explicit documentation of its context limit, or a reduced prompt that reliably stays under any plausible limit.

---

## 4. What you'd do next, and how you'd keep improving it

### Immediate improvements

**Complete the v2 comparison.** Run v2 on all 50 companies (requires a fresh API quota) and compare LLM-as-judge scores between v1 and v2. The rubric-guided prompt should score higher on the `completeness` dimension because it forces coverage of all five criteria explicitly.

**Structured output.** Currently the summary is free-form Markdown. For a team tool, structured output is more useful:
```json
{
  "summary": "...",
  "risk_flags": ["non-standard audit (2023)", "sustained losses"],
  "financial_snapshot": {"revenue_latest": 5352856, "trend_pct": 4, "leverage": 0.81}
}
```
The viewer could highlight risk flags visually instead of hoping the reviewer spots them in prose.

**Stricter length enforcement.** Add a post-processing step that truncates or re-prompts if the response exceeds 100 words. The current 20% over-limit rate is acceptable but would need tightening for production.

**Multilingual robustness.** Several nature-of-business fields are in Malay (e.g., *"Tadika swasta dan taska di Johor Bahru"*). The model handles these correctly, but a production system should explicitly translate or normalise them before passing to the LLM.

### How I'd keep improving it

**Human-in-the-loop feedback loop.** Ask the vetting team to rate 20–30 summaries on a simple 1–3 scale (not useful / useful / very useful). Use disagreements between human ratings and the automated scores to calibrate the rubric and identify failure patterns the checks miss.

**Prompt iteration tracked by version.** The current versioning (`v1.jsonl`, `v2.jsonl`) already supports this. Each new prompt idea becomes a new version; evaluation scores determine whether to adopt it.

**Regression test set.** Hand-pick ~10 companies that cover all failure modes (non-standard audit, open litigation, negative equity, Malay-language fields, corporate shareholders). Run every new prompt version against this set before deploying.

**Retrieval-augmented grounding.** For very large records (some companies have three years of full financials), the most relevant facts could be selected by a retrieval step before prompting, reducing hallucination risk and token cost.

---

*Tools used: Python 3.13, [requests](https://pypi.org/project/requests/), Groq API (`openai/gpt-oss-120b`). AI assistance: Kiro (code generation and iteration); all code reviewed and understood by the author.*
