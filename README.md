# Gangnam Beauty Guide — Agentic Review Pipeline

A small, auditable workflow for turning noisy Korean clinic reviews into normalized,
translated, deduplicated, trust-scored artifacts ready for syndication.

The project is deliberately runnable with the Python standard library: no API keys,
network calls, or credentials are required. The included clinics, surgeons, reviews,
and verification registries are synthetic demo fixtures.

## Why this workflow exists

Review syndication is not one prompt. Each stage has a different failure boundary and
produces an explicit handoff that the next stage can validate:

| Step | Agent | Handoff | Failure behavior |
| --- | --- | --- | --- |
| 1 | `CollectAgent` | Parsed source records + source metadata | Quarantines malformed JSON lines |
| 2 | `NormalizeAndTranslateAgent` | Canonical clinic/procedure records + translation status | Removes exact and high-confidence near duplicates |
| 3 | `ValidateAndTrustAgent` | Publishable records + evidence-based trust signals | Rejects bad dates, ratings, missing fields, and out-of-scope procedures |
| 4 | `PublishAgent` | Curated JSON, leaderboard CSV, and complete run trace | Stages all payloads before replacing public artifacts |

The resulting `run.json` is the audit trail: it records the trigger, input/output count,
structured rejection reasons, input SHA-256, and artifacts for every step—including the
publish step itself.

## Run it

Python 3.10+ is required.

```bash
git clone https://github.com/rahulvashodia16/gangnam-beauty-guide.git
cd gangnam-beauty-guide
python3 -m src.gangnam_workflow \
  --input data/raw_reviews.jsonl \
  --outdir output \
  --run-name demo
```

The fixture run demonstrates both happy and unhappy paths:

```text
8 collected → 1 duplicate removed → 1 invalid/out-of-scope row rejected → 6 published
```

## Outputs

```text
output/
├── demo-curated.json   # Valid JSON array of publishable reviews
├── demo-summary.csv    # Clinic/procedure ranking summary
└── demo-run.json       # Complete step trace, failures, hashes, and artifact paths
```

Example failure envelope:

```json
{
  "code": "invalid_record",
  "record_id": "KR-006",
  "reasons": ["bad_date", "procedure_out_of_scope"]
}
```

Failures are data, not swallowed exceptions. A malformed source row or review does not
prevent valid records from reaching the publish step.

## Trust score design

The score measures evidence quality—not whether the reviewer left a positive rating.
That separation avoids treating a five-star opinion as proof that a review is genuine.

| Signal | Maximum points |
| --- | ---: |
| Clinic found in the demo verification registry | 25 |
| Surgeon found in the demo verification registry | 25 |
| Source provenance tier | 15 |
| Photo evidence declared | 15 |
| Price disclosed | 10 |
| Procedure is in platform scope | 10 |

Every curated record contains both the total `trust_score` and the component-level
`trust_evidence`, so downstream ranking decisions remain explainable.

## Correctness and safety properties

- Clinic aliases use Unicode normalization, whitespace normalization, and case-folded lookup.
- Procedure aliases distinguish aesthetic treatments from unrelated medical procedures.
- Korean fixture translations are deterministic; unknown Korean is labeled `requires_model`
  instead of being presented as a confident translation.
- Deduplication uses SHA-256 exact fingerprints plus entity-scoped character-shingle similarity.
- Dates are parsed from ISO 8601 and normalized to explicit UTC.
- Unsafe run names such as `../escape` are rejected before paths are constructed.
- Curated `.json` is a real JSON array, not newline-delimited JSON with the wrong extension.
- Outputs are written to a staging directory before existing artifacts are replaced.
- The run trace contains all four agent steps and a hash of the exact input corpus.

## Test it

```bash
python3 -m pip install -e '.[dev]'
python3 -m pytest -q
```

The test suite covers agent handoffs, malformed JSON recovery, exact and near duplicate
handling, alias normalization, translation fallback status, UTC conversion, structured
validation failures, trust-score semantics, safe filenames, artifact validity, and the
end-to-end fixture counts. GitHub Actions runs the suite on Python 3.10 and 3.12 and also
executes a CLI smoke test.

## Repository structure

```text
.
├── .github/workflows/ci.yml
├── data/raw_reviews.jsonl
├── src/gangnam_workflow.py
├── tests/test_workflow.py
├── pyproject.toml
└── README.md
```

## Production boundary

This is an interview-sized vertical slice, not a claim that deterministic dictionaries
replace production translation or identity verification. A production version would put
licensed-source connectors ahead of `CollectAgent`, use a Korean-capable translation model
behind a provider interface, resolve clinics/surgeons against authoritative registries,
store raw provenance immutably, calibrate near-duplicate thresholds on labeled pairs, and
route uncertain trust decisions to human review.
