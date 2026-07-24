"""Deterministic, auditable review-syndication workflow for Gangnam Beauty Guide.

The agents in this module use explicit handoff contracts so every normalization,
rejection, trust signal, and published artifact can be inspected and replayed.
The demo intentionally uses no network calls or credentials.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


Review = Dict[str, Any]
Failure = Dict[str, Any]

RUN_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HANGUL_PATTERN = re.compile(r"[\uac00-\ud7a3]")


def _compact_whitespace(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _lookup_key(value: Any) -> str:
    return _compact_whitespace(value).casefold()


_PROCEDURE_ALIASES = {
    "쌍꺼풀": "double_eyelid",
    "double eyelid": "double_eyelid",
    "double-eyelid": "double_eyelid",
    "보톡스": "botox",
    "botox": "botox",
    "코성형": "rhinoplasty",
    "rhinoplasty": "rhinoplasty",
    "리쥬베네이션": "skin_rejuvenation",
    "피부 리쥬베네이션": "skin_rejuvenation",
    "skin rejuvenation": "skin_rejuvenation",
    "레이저": "laser_resurfacing",
    "laser resurfacing": "laser_resurfacing",
    "안면윤곽": "facial_contouring",
    "facial contouring": "facial_contouring",
    "라식": "vision_correction",
    "시력교정": "vision_correction",
}
PROCEDURE_CANON = {_lookup_key(alias): canonical for alias, canonical in _PROCEDURE_ALIASES.items()}
SUPPORTED_PROCEDURES = {
    "botox",
    "double_eyelid",
    "facial_contouring",
    "laser_resurfacing",
    "rhinoplasty",
    "skin_rejuvenation",
}

_CLINIC_ALIASES = {
    "서울뷰티 메디컬": "서울뷰티 메디컬",
    "서울뷰티 medical": "서울뷰티 메디컬",
    "한강 성형외과": "한강성형외과",
    "한강성형외과": "한강성형외과",
    "이너메디뷰티": "이너메디뷰티",
    "이너 메디 뷰티": "이너메디뷰티",
    "뷰티허브": "뷰티허브",
}
CLINIC_CANON = {_lookup_key(alias): canonical for alias, canonical in _CLINIC_ALIASES.items()}

VERIFIED_CLINICS = {"서울뷰티 메디컬", "한강성형외과"}
VERIFIED_SURGEONS = {"김민수 원장", "박영수", "Dr. Kim"}
_VERIFIED_CLINIC_KEYS = {_lookup_key(value) for value in VERIFIED_CLINICS}
_VERIFIED_SURGEON_KEYS = {_lookup_key(value) for value in VERIFIED_SURGEONS}

SOURCE_TRUST_POINTS = {
    "naver": 15.0,
    "daum": 14.0,
    "google": 10.0,
    "kakao_blog": 7.0,
    "forum": 4.0,
}

EXACT_TRANSLATIONS = {
    "시술 전후 차이가 매우 큽니다. 회복도 빨랐고 의사 상담도 꼼꼼했어요.": (
        "The before-and-after difference was substantial. Recovery was quick, "
        "and the doctor was thorough during the consultation."
    ),
    "가격이 합리적이고 피부가 훨씬 매끄러워졌습니다. 예약이 약간 불편했습니다.": (
        "The price felt reasonable and my skin became much smoother. "
        "Booking was slightly inconvenient."
    ),
    "의사 설명이 짧았고 회복 후 재부기 느낌이 조금 있었어요.": (
        "The doctor's explanation was brief, and I noticed some swelling again during recovery."
    ),
    "후기 업로드를 부탁드립니다": "Please upload a review.",
    "가격이 비싸지만 관리가 정확했습니다. 재방문 의사 있어요.": (
        "It was expensive, but the treatment was precise. I would return."
    ),
    "입맛에 딱 맞는 V라인 교정. 스태프 응대도 굿.": (
        "The V-line correction matched what I wanted, and the staff were helpful."
    ),
}

TOKEN_TRANSLATIONS = {
    "시술": "procedure",
    "전후": "before and after",
    "회복": "recovery",
    "가격": "price",
    "의사": "doctor",
    "상담": "consultation",
}


def now_iso() -> str:
    """Return an RFC 3339 UTC timestamp without a naive datetime."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def clean_text_for_dedupe(text: str) -> str:
    """Create a Unicode-aware comparison key while retaining Korean characters."""

    return re.sub(r"[\W_]+", "", _lookup_key(text), flags=re.UNICODE)


def near_duplicate_similarity(left: str, right: str, shingle_width: int = 3) -> float:
    """Return character-shingle Jaccard similarity for multilingual review text."""

    def shingles(value: str) -> set[str]:
        cleaned = clean_text_for_dedupe(value)
        if len(cleaned) <= shingle_width:
            return {cleaned} if cleaned else set()
        return {
            cleaned[index : index + shingle_width]
            for index in range(len(cleaned) - shingle_width + 1)
        }

    left_shingles = shingles(left)
    right_shingles = shingles(right)
    if not left_shingles or not right_shingles:
        return 0.0
    return len(left_shingles & right_shingles) / len(left_shingles | right_shingles)


def normalize_procedure(value: str) -> str:
    key = _lookup_key(value)
    if not key:
        return "other"
    if key in PROCEDURE_CANON:
        return PROCEDURE_CANON[key]
    slug = re.sub(r"[^a-z0-9]+", "_", key).strip("_")
    return slug or "other"


def normalize_clinic(value: str) -> str:
    compact = _compact_whitespace(value)
    return CLINIC_CANON.get(_lookup_key(compact), compact)


def normalize_surgeon(value: str) -> str:
    return _compact_whitespace(value)


@dataclass(frozen=True)
class TranslationResult:
    text: str
    status: str


def translate_review(review_text: str) -> TranslationResult:
    """Translate fixtures deterministically and mark unknown Korean for model review."""

    compact = _compact_whitespace(review_text)
    if not compact:
        return TranslationResult(text="", status="empty")
    if not HANGUL_PATTERN.search(compact):
        return TranslationResult(text=compact, status="source_english")
    if compact in EXACT_TRANSLATIONS:
        return TranslationResult(text=EXACT_TRANSLATIONS[compact], status="dictionary_exact")

    translated = compact
    for korean, english in sorted(TOKEN_TRANSLATIONS.items(), key=lambda item: len(item[0]), reverse=True):
        translated = translated.replace(korean, english)
    status = "dictionary_partial" if translated != compact else "requires_model"
    if HANGUL_PATTERN.search(translated):
        status = "requires_model"
    return TranslationResult(text=translated, status=status)


def translate_ko_to_en(review_ko: str) -> str:
    """Compatibility wrapper used by callers that only need translated text."""

    return translate_review(review_ko).text


def _is_positive_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _trust_components(item: Mapping[str, Any]) -> Dict[str, float]:
    source = _lookup_key(item.get("source", ""))
    has_price = any(
        _is_positive_number(item.get(field_name)) for field_name in ("price_krw", "price_usd")
    )
    return {
        "verified_clinic": 25.0
        if _lookup_key(item.get("clinic_name", "")) in _VERIFIED_CLINIC_KEYS
        else 0.0,
        "verified_surgeon": 25.0
        if _lookup_key(item.get("surgeon", "")) in _VERIFIED_SURGEON_KEYS
        else 0.0,
        "source_provenance": SOURCE_TRUST_POINTS.get(source, 0.0),
        "photo_evidence": 15.0 if item.get("has_photos") is True else 0.0,
        "price_disclosed": 10.0 if has_price else 0.0,
        "procedure_in_scope": 10.0
        if item.get("procedure_canonical") in SUPPORTED_PROCEDURES
        else 0.0,
    }


def score_review(item: Mapping[str, Any]) -> Tuple[float, Dict[str, bool]]:
    """Score evidence quality, deliberately excluding the review's sentiment rating."""

    components = _trust_components(item)
    flags = {
        "verified_clinic": bool(components["verified_clinic"]),
        "verified_surgeon": bool(components["verified_surgeon"]),
    }
    return round(min(sum(components.values()), 100.0), 2), flags


def parse_date(value: Any) -> Optional[str]:
    """Parse an ISO timestamp and normalize it to explicit UTC."""

    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    if candidate.endswith("Z"):
        candidate = f"{candidate[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_run_name(run_name: str) -> str:
    if not RUN_NAME_PATTERN.fullmatch(run_name):
        raise ValueError(
            "run_name must start with an alphanumeric character and contain only "
            "letters, numbers, '.', '_' or '-' (maximum 64 characters)"
        )
    return run_name


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class PipelineStep:
    step: str
    triggered_by: str
    input_count: int = 0
    output_count: int = 0
    output: Dict[str, Any] = field(default_factory=dict)
    failures: List[Failure] = field(default_factory=list)

    def reject(self, code: str, **context: Any) -> None:
        self.failures.append({"code": code, **context})


class CollectAgent:
    """Collect JSON objects from JSONL while quarantining malformed lines."""

    def run(self, input_path: Path) -> Tuple[List[Review], PipelineStep]:
        step = PipelineStep(step="collect", triggered_by=f"ReadFile:{input_path.name}")
        records: List[Review] = []
        attempted = 0

        with input_path.open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                attempted += 1
                try:
                    payload = json.loads(line)
                    if not isinstance(payload, dict):
                        raise ValueError("expected a JSON object")
                    payload["source_line"] = line_number
                    records.append(payload)
                except (json.JSONDecodeError, ValueError) as exc:
                    step.reject("invalid_json", source_line=line_number, detail=str(exc))

        step.input_count = attempted
        step.output_count = len(records)
        step.output = {
            "sources_seen": sorted({_lookup_key(record.get("source", "")) for record in records}),
            "lines_rejected": len(step.failures),
        }
        return records, step


class NormalizeAndTranslateAgent:
    """Normalize entities, translate text, and remove exact or near duplicates."""

    def __init__(self, near_duplicate_threshold: float = 0.9) -> None:
        if not 0.0 <= near_duplicate_threshold <= 1.0:
            raise ValueError("near_duplicate_threshold must be between 0 and 1")
        self.near_duplicate_threshold = near_duplicate_threshold

    def run(self, records: Sequence[Review]) -> Tuple[List[Review], PipelineStep]:
        step = PipelineStep(step="normalize_translate", triggered_by="CollectAgent output")
        step.input_count = len(records)
        seen: Dict[str, str] = {}
        seen_by_entity: Dict[Tuple[str, str, str], List[Tuple[str, str]]] = defaultdict(list)
        output: List[Review] = []
        translation_counts: Counter[str] = Counter()

        for original in records:
            record = dict(original)
            clinic_raw = _compact_whitespace(record.get("clinic_name", ""))
            procedure_raw = _compact_whitespace(record.get("procedure", ""))
            review_raw = _compact_whitespace(record.get("review_text", ""))

            record["clinic_name_raw"] = clinic_raw
            record["procedure_raw"] = procedure_raw
            record["clinic_name"] = normalize_clinic(clinic_raw)
            record["surgeon"] = normalize_surgeon(record.get("surgeon", ""))
            record["procedure_canonical"] = normalize_procedure(procedure_raw)
            record["source"] = _lookup_key(record.get("source", ""))
            record["review_text"] = review_raw
            record["review_text_ko"] = review_raw

            translation = translate_review(review_raw)
            record["review_text_en"] = translation.text
            record["translation_status"] = translation.status
            translation_counts[translation.status] += 1

            fingerprint_source = "|".join(
                (
                    _lookup_key(record["clinic_name"]),
                    _lookup_key(record["surgeon"]),
                    record["procedure_canonical"],
                    clean_text_for_dedupe(review_raw),
                )
            )
            fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()
            record["dedupe_fingerprint"] = fingerprint

            record_id = str(record.get("id") or "<missing>")
            if fingerprint in seen:
                step.reject(
                    "duplicate_review",
                    record_id=record_id,
                    kept_record_id=seen[fingerprint],
                    fingerprint=fingerprint,
                    match_type="exact",
                    similarity=1.0,
                )
                continue

            entity_key = (
                _lookup_key(record["clinic_name"]),
                _lookup_key(record["surgeon"]),
                record["procedure_canonical"],
            )
            best_match_id: Optional[str] = None
            best_similarity = 0.0
            if len(clean_text_for_dedupe(review_raw)) >= 20:
                for candidate_id, candidate_text in seen_by_entity[entity_key]:
                    similarity = near_duplicate_similarity(review_raw, candidate_text)
                    if similarity > best_similarity:
                        best_match_id = candidate_id
                        best_similarity = similarity
            if best_match_id is not None and best_similarity >= self.near_duplicate_threshold:
                step.reject(
                    "duplicate_review",
                    record_id=record_id,
                    kept_record_id=best_match_id,
                    fingerprint=fingerprint,
                    match_type="near",
                    similarity=round(best_similarity, 4),
                )
                continue

            seen[fingerprint] = record_id
            seen_by_entity[entity_key].append((record_id, review_raw))
            output.append(record)

        duplicates_removed = len(step.failures)
        step.output_count = len(output)
        step.output = {
            "duplicates_removed": duplicates_removed,
            "dedupe_rate": round(duplicates_removed / step.input_count, 4) if step.input_count else 0.0,
            "translation_status_counts": dict(sorted(translation_counts.items())),
        }
        return output, step


class ValidateAndTrustAgent:
    """Enforce the publish contract and score verifiable evidence signals."""

    REQUIRED = {
        "id",
        "clinic_name",
        "surgeon",
        "procedure_canonical",
        "rating",
        "source",
        "review_text",
    }

    @staticmethod
    def _missing(value: Any) -> bool:
        return value is None or (isinstance(value, str) and not value.strip())

    def run(self, records: Sequence[Review]) -> Tuple[List[Review], PipelineStep]:
        step = PipelineStep(step="validate_trust", triggered_by="NormalizeAndTranslateAgent output")
        step.input_count = len(records)
        valid: List[Review] = []

        for original in records:
            record = dict(original)
            reasons = [
                f"missing:{field_name}"
                for field_name in sorted(self.REQUIRED)
                if self._missing(record.get(field_name))
            ]

            rating: Optional[float] = None
            if not self._missing(record.get("rating")) and not isinstance(record.get("rating"), bool):
                try:
                    rating = float(record["rating"])
                except (TypeError, ValueError):
                    rating = None
            if rating is None or not 1.0 <= rating <= 5.0:
                reasons.append("invalid_rating")

            created_at_iso = parse_date(record.get("created_at"))
            if created_at_iso is None:
                reasons.append("bad_date")

            if record.get("procedure_canonical") not in SUPPORTED_PROCEDURES:
                reasons.append("procedure_out_of_scope")

            if reasons:
                step.reject(
                    "invalid_record",
                    record_id=str(record.get("id") or "<missing>"),
                    reasons=sorted(set(reasons)),
                )
                continue

            record["rating"] = rating
            record["created_at_iso"] = created_at_iso
            trust_score, trust_flags = score_review(record)
            record["trust_score"] = trust_score
            record.update(trust_flags)
            record["trust_evidence"] = _trust_components(record)
            valid.append(record)

        reason_counts: Counter[str] = Counter(
            reason for failure in step.failures for reason in failure.get("reasons", [])
        )
        step.output_count = len(valid)
        step.output = {
            "records_rejected": len(step.failures),
            "rejection_reason_counts": dict(sorted(reason_counts.items())),
        }
        return valid, step


def _render_summary_csv(rows: Sequence[Mapping[str, Any]]) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["clinic_name", "procedure", "count", "avg_trust_score", "avg_rating"])
    for row in rows:
        writer.writerow(
            [
                row["clinic_name"],
                row["procedure"],
                row["count"],
                row["avg_trust_score"],
                row["avg_rating"],
            ]
        )
    return stream.getvalue()


def _publish_atomically(outdir: Path, payloads: Mapping[Path, str], run_name: str) -> None:
    """Stage every payload before replacing any public artifact."""

    with tempfile.TemporaryDirectory(prefix=f".{run_name}-", dir=outdir) as temporary_directory:
        staging_dir = Path(temporary_directory)
        staged_paths: Dict[Path, Path] = {}
        for destination, content in payloads.items():
            staged = staging_dir / destination.name
            staged.write_text(content, encoding="utf-8")
            staged_paths[destination] = staged
        for destination, staged in staged_paths.items():
            staged.replace(destination)


class PublishAgent:
    """Publish curated JSON, a leaderboard CSV, and a complete audit trace."""

    def run(
        self,
        records: Sequence[Review],
        outdir: Path,
        run_name: str,
        prior_steps: Sequence[PipelineStep],
        input_sha256: str,
    ) -> PipelineStep:
        validate_run_name(run_name)
        step = PipelineStep(
            step="publish",
            triggered_by="ValidateAndTrustAgent output",
            input_count=len(records),
            output_count=len(records),
        )
        outdir.mkdir(parents=True, exist_ok=True)

        curated_path = outdir / f"{run_name}-curated.json"
        summary_path = outdir / f"{run_name}-summary.csv"
        run_path = outdir / f"{run_name}-run.json"
        artifact_paths = [curated_path, summary_path, run_path]
        step.output = {
            "artifacts": [str(path) for path in artifact_paths],
            "kept": len(records),
        }

        all_steps = [*prior_steps, step]
        failed_total = sum(len(item.failures) for item in all_steps)
        run_object = {
            "run_id": run_name,
            "created_at_utc": now_iso(),
            "status": "completed_with_rejections" if failed_total else "completed",
            "input_sha256": input_sha256,
            "steps": [asdict(item) for item in all_steps],
            "artifacts": {
                "curated_reviews": str(curated_path),
                "summary_csv": str(summary_path),
                "run_trace": str(run_path),
            },
            "kept": len(records),
            "failed_total": failed_total,
        }

        leaderboard = self._build_leaderboard(records)
        payloads = {
            curated_path: json.dumps(list(records), ensure_ascii=False, indent=2) + "\n",
            summary_path: _render_summary_csv(leaderboard),
            run_path: json.dumps(run_object, ensure_ascii=False, indent=2) + "\n",
        }
        _publish_atomically(outdir, payloads, run_name)
        return step

    @staticmethod
    def _build_leaderboard(records: Sequence[Review]) -> List[Review]:
        buckets: Dict[Tuple[str, str], List[Review]] = defaultdict(list)
        for record in records:
            buckets[(record["clinic_name"], record["procedure_canonical"])].append(record)

        leaderboard: List[Review] = []
        for (clinic_name, procedure), items in buckets.items():
            count = len(items)
            leaderboard.append(
                {
                    "clinic_name": clinic_name,
                    "procedure": procedure,
                    "count": count,
                    "avg_trust_score": round(
                        sum(float(item["trust_score"]) for item in items) / count, 2
                    ),
                    "avg_rating": round(sum(float(item["rating"]) for item in items) / count, 2),
                }
            )

        leaderboard.sort(
            key=lambda row: (
                -float(row["avg_trust_score"]),
                -float(row["avg_rating"]),
                -int(row["count"]),
                str(row["clinic_name"]),
                str(row["procedure"]),
            )
        )
        return leaderboard


def run_pipeline(input_path: Path, outdir: Path, run_name: str) -> Dict[str, Any]:
    validate_run_name(run_name)
    if not input_path.is_file():
        raise FileNotFoundError(f"input file not found: {input_path}")

    input_sha256 = sha256_file(input_path)
    collected, collect_step = CollectAgent().run(input_path)
    normalized, normalize_step = NormalizeAndTranslateAgent().run(collected)
    validated, validate_step = ValidateAndTrustAgent().run(normalized)
    publish_step = PublishAgent().run(
        validated,
        outdir,
        run_name,
        [collect_step, normalize_step, validate_step],
        input_sha256,
    )
    steps = [collect_step, normalize_step, validate_step, publish_step]
    failed_total = sum(len(step.failures) for step in steps)
    return {
        "run_name": run_name,
        "status": "completed_with_rejections" if failed_total else "completed",
        "input_sha256": input_sha256,
        "failed_total": failed_total,
        "steps": [asdict(step) for step in steps],
    }


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Gangnam Beauty Guide review-syndication pipeline")
    parser.add_argument("--input", required=True, help="Path to an input JSONL review file.")
    parser.add_argument(
        "--outdir",
        default="output",
        help="Directory where curated artifacts will be written.",
    )
    parser.add_argument(
        "--run-name",
        default=now_iso().replace(":", "-"),
        help="Safe identifier used as the artifact filename prefix.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Iterable[str]] = None) -> None:
    args = parse_args(argv)
    report = run_pipeline(Path(args.input), Path(args.outdir), args.run_name)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
