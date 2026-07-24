# Gangnam Beauty Guide – Agentic Review Pipeline

This is a tiny, self-contained project that implements a **multi-step agentic workflow** for:

1. **Collect** raw review snippets from multiple Korean sources.
2. **Normalize + Translate + De-duplicate** clinic/procedure/reviewer data.
3. **Validate + Trust-score + Publish** cleaned outputs for syndication.

No credentials are required to run this demo.

## Run it

```bash
cd gangnam-beauty-guide-agentic-workflow
python3 -m src.gangnam_workflow \
  --input data/raw_reviews.jsonl \
  --outdir output \
  --run-name demo
```

## What it produces

- `output/<run_name>-curated.json`: cleaned review records.
- `output/<run_name>-summary.csv`: clinic+procedure leaderboard by trust score.
- `output/<run_name>-run.json`: structured step-by-step pipeline trace.

## Repo structure

- `src/gangnam_workflow.py`: all agent classes and CLI.
- `data/raw_reviews.jsonl`: sample raw review corpus.
- `tests/test_workflow.py`: lightweight checks for dedupe and scoring.

## Why this fits the interview brief

- At least 3 distinct agent steps with explicit handoff contracts.
- Deterministic local execution and transparent diagnostics.
- Failure handling and rerun-friendly artifacts (`run.json`).
