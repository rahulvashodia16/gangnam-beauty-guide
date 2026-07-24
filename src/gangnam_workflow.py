"""Small multi-agent pipeline for review ingestion, normalization, and publishing."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


PROCEDURE_CANON = {
    "쌍꺼풀": "double_eyelid",
    "double eyelid": "double_eyelid",
    "double-eyelid": "double_eyelid",
    "보톡스": "botox",
    "botox": "botox",
    "리쥬베네이션": "rhinoplasty",
    "라식": "lasik",
    "rhinoplasty": "rhinoplasty",
    "시력교정": "rhinoplasty",
}

CLINIC_CANON = {
    "서울뷰티 메디컬": "서울뷰티 메디컬",
    "서울뷰티 medical": "서울뷰티 메디컬",
    "한강 성형외과": "한강성형외과",
    "한강성형외과": "한강성형외과",
    "이너메디뷰티": "이너메디뷰티",
    "이너 메디 뷰티": "이너메디뷰티",
    "뷰티허브": "뷰티허브",
}

VERIFIED_CLINICS = {"서울뷰티 메디컬", "한강성형외과"}
VERIFIED_SURGEONS = {"김민수 원장", "박영수", "Dr. Kim"}


def now_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def clean_text_for_dedupe(text: str) -> str:
    normalized = re.sub(r"\W+", "", text.lower(), flags=re.UNICODE)
    normalized = re.sub(r"\s+", "", normalized)
    return normalized.strip()


def normalize_procedure(value: str) -> str:
    if not value:
        return "other"
    key = value.strip().lower()
    return PROCEDURE_CANON.get(key, key.replace(" ", "_"))


def normalize_clinic(value: str) -> str:
    if not value:
        return ""
    key = " ".join(value.split())
    return CLINIC_CANON.get(key, key)


def translate_ko_to_en(review_ko: str) -> str:
    # tiny deterministic translator stub: no external APIs, no secrets.
    dictionary = {
        "시술": "procedure",
        "전후": "before and after",
        "회복": "recovery",
        "매우": "very",
        "가격": "price",
        "의사": "doctor",
        "상담": "consultation",
        "차이가": "difference",
        "매우 짧았": "short",
        "재부기": "swelling",
        "정확": "accurate",
    }
    translated = review_ko
    for ko, en in dictionary.items():
        translated = translated.replace(ko, en)
    if any("\uac00" <= ch <= "\ud7a3" for ch in translated):
        translated = translated + " [translation fallback: needs polish]"
    return translated


def score_review(item: Dict[str, Any]) -> Tuple[float, Dict[str, bool]]:
    trust = {
        "verified_clinic": item.get("clinic_name") in VERIFIED_CLINICS,
        "verified_surgeon": item.get("surgeon") in VERIFIED_SURGEONS,
    }
    rating = item.get("rating", 0) or 0
    photo_bonus = 10.0 if item.get("has_photos") else 0.0
    clinic_bonus = 12.0 if trust["verified_clinic"] else 0.0
    surgeon_bonus = 8.0 if trust["verified_surgeon"] else 0.0
    source_bonus = 5.0 if item.get("source") in {"naver", "google", "daum"} else 0.0
    score = max(0.0, (float(rating) / 5.0) * 60.0 + photo_bonus + clinic_bonus + surgeon_bonus + source_bonus)
    return round(min(score, 100.0), 2), trust


def parse_date(value: str) -> Optional[str]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).isoformat()
    except Exception:
        return None


@dataclass
class PipelineStep:
    step: str
    triggered_by: str
    input_count: int = 0
    output_count: int = 0
    output: Dict[str, Any] = field(default_factory=dict)
    failures: List[str] = field(default_factory=list)


class CollectAgent:
    """Collect raw records from JSONL files."""

    def run(self, input_path: Path) -> Tuple[List[Dict[str, Any]], PipelineStep]:
        step = PipelineStep(step="collect", triggered_by=f"ReadFile:{input_path.name}")
        records: List[Dict[str, Any]] = []
        with input_path.open("r", encoding="utf-8") as f:
            for line_no, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                    if not isinstance(payload, dict):
                        raise ValueError("Not a JSON object")
                    payload["source_line"] = line_no
                    records.append(payload)
                except Exception as exc:
                    step.failures.append(f"line={line_no}: {exc}")
        step.input_count = len(records)
        step.output_count = len(records)
        step.output = {"sources_seen": sorted({r.get("source", "") for r in records})}
        return records, step


class NormalizeAndTranslateAgent:
    """Normalize clinic/procedure fields, translate review bodies, and dedupe."""

    def run(self, records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], PipelineStep]:
        step = PipelineStep(step="normalize_translate", triggered_by="CollectAgent output")
        step.input_count = len(records)
        seen: Dict[str, str] = {}
        output: List[Dict[str, Any]] = []

        for record in records:
            record = dict(record)
            record["clinic_name"] = normalize_clinic(record.get("clinic_name", ""))
            record["procedure_canonical"] = normalize_procedure(record.get("procedure", ""))
            record["review_text_en"] = translate_ko_to_en(record.get("review_text", ""))
            record["review_text_ko"] = record.get("review_text", "")

            signature = hashlib.sha1(
                (
                    f'{record.get("clinic_name")}|{record.get("surgeon","")}|'
                    f'{record["procedure_canonical"]}|'
                    f'{clean_text_for_dedupe(record.get("review_text", ""))}'
                ).encode("utf-8")
            ).hexdigest()

            if signature in seen:
                step.failures.append(
                    f"duplicate_removed id={record.get('id')} kept={seen[signature]}"
                )
                continue
            seen[signature] = record.get("id", "<missing>")
            output.append(record)

        step.output_count = len(output)
        step.output = {"dedupe_ratio": f"{step.failures.__len__()}/{step.input_count}"}
        return output, step


class ValidateAndTrustAgent:
    """Validate required fields, compute trust score, and structure output."""

    REQUIRED = {"id", "clinic_name", "surgeon", "procedure_canonical", "rating", "source"}

    def run(self, records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], PipelineStep]:
        step = PipelineStep(step="validate_trust", triggered_by="NormalizeAndTranslateAgent output")
        step.input_count = len(records)
        good: List[Dict[str, Any]] = []

        for record in records:
            missing = [field for field in self.REQUIRED if not record.get(field)]
            rating = record.get("rating")
            created = parse_date(record.get("created_at", ""))

            if missing or not isinstance(rating, (int, float)) or not (1 <= float(rating) <= 5):
                step.failures.append(f"invalid_record id={record.get('id')}")
                continue
            if created is None:
                step.failures.append(f"bad_date id={record.get('id')} value={record.get('created_at')}")
                continue

            trust_score, trust_flags = score_review(record)
            record = dict(record)
            record["created_at_iso"] = created
            record["trust_score"] = trust_score
            record.update(trust_flags)
            good.append(record)

        step.output_count = len(good)
        return good, step


class PublishAgent:
    """Write curated outputs to JSON, CSV, and trace file."""

    def run(self, records: List[Dict[str, Any]], outdir: Path, run_name: str, steps: List[PipelineStep]) -> PipelineStep:
        step = PipelineStep(step="publish", triggered_by="ValidateAndTrustAgent output")
        step.input_count = len(records)
        outdir.mkdir(parents=True, exist_ok=True)

        curated_path = outdir / f"{run_name}-curated.json"
        summary_path = outdir / f"{run_name}-summary.csv"
        run_path = outdir / f"{run_name}-run.json"

        with curated_path.open("w", encoding="utf-8") as f:
            for review in records:
                f.write(json.dumps(review, ensure_ascii=False))
                f.write("\n")

        leaderboard = self._build_leaderboard(records)
        with summary_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["clinic_name", "procedure", "count", "avg_trust_score", "avg_rating"])
            for row in leaderboard:
                writer.writerow(
                    [
                        row["clinic_name"],
                        row["procedure"],
                        row["count"],
                        row["avg_trust_score"],
                        row["avg_rating"],
                    ]
                )

        run_obj = {
            "run_id": run_name,
            "created_at_utc": now_iso(),
            "steps": [asdict(step_) for step_ in steps],
            "artifacts": {
                "curated_reviews": str(curated_path),
                "summary_csv": str(summary_path),
            },
            "kept": len(records),
            "failed_total": sum(len(x.failures) for x in steps),
        }
        run_path.write_text(json.dumps(run_obj, ensure_ascii=False, indent=2), encoding="utf-8")

        step.output_count = len(records)
        step.output = {
            "artifacts": [str(curated_path), str(summary_path), str(run_path)],
            "kept": len(records),
        }
        return step

    @staticmethod
    def _build_leaderboard(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        buckets = defaultdict(list)
        for record in records:
            buckets[(record["clinic_name"], record["procedure_canonical"])].append(record)

        out = []
        for (clinic_name, procedure), items in buckets.items():
            count = len(items)
            avg_score = round(sum(i["trust_score"] for i in items) / count, 2)
            avg_rating = round(sum(float(i["rating"]) for i in items) / count, 2)
            out.append(
                {
                    "clinic_name": clinic_name,
                    "procedure": procedure,
                    "count": count,
                    "avg_trust_score": avg_score,
                    "avg_rating": avg_rating,
                }
            )
        out.sort(key=lambda x: (x["avg_trust_score"], x["avg_rating"], x["count"]), reverse=True)
        return out


def run_pipeline(input_path: Path, outdir: Path, run_name: str) -> Dict[str, Any]:
    collect = CollectAgent()
    normalize = NormalizeAndTranslateAgent()
    validate = ValidateAndTrustAgent()
    publish = PublishAgent()

    collected, step1 = collect.run(input_path)
    normalized, step2 = normalize.run(collected)
    validated, step3 = validate.run(normalized)
    step4 = publish.run(validated, outdir, run_name, [step1, step2, step3])
    step4.input_count = len(validated)

    return {
        "run_name": run_name,
        "steps": [asdict(step) for step in [step1, step2, step3, step4]],
    }


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Gangnam beauty guide agentic pipeline")
    parser.add_argument(
        "--input",
        required=True,
        help="Path to input JSONL reviews file.",
    )
    parser.add_argument(
        "--outdir",
        default="output",
        help="Directory where artifacts will be written.",
    )
    parser.add_argument(
        "--run-name",
        default=now_iso().replace(":", "-"),
        help="Run identifier used for artifact file names.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Iterable[str]] = None) -> None:
    args = parse_args(argv)
    input_path = Path(args.input)
    outdir = Path(args.outdir)
    if not input_path.exists():
        raise FileNotFoundError(f"input file not found: {input_path}")

    report = run_pipeline(input_path, outdir, args.run_name)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
