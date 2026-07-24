import csv
import json
from pathlib import Path

import pytest

from src.gangnam_workflow import (
    CollectAgent,
    NormalizeAndTranslateAgent,
    ValidateAndTrustAgent,
    clean_text_for_dedupe,
    normalize_clinic,
    normalize_procedure,
    near_duplicate_similarity,
    parse_date,
    run_pipeline,
    score_review,
    translate_review,
    validate_run_name,
)


def raw_review(**overrides):
    review = {
        "id": "KR-test",
        "clinic_name": "서울뷰티 메디컬",
        "surgeon": "김민수 원장",
        "procedure": "쌍꺼풀",
        "review_text": "시술 결과가 좋아요",
        "rating": 5,
        "source": "naver",
        "created_at": "2026-06-10T10:00:00",
        "has_photos": True,
        "price_krw": 1_800_000,
    }
    review.update(overrides)
    return review


def normalized_review(**overrides):
    normalized, _ = NormalizeAndTranslateAgent().run([raw_review(**overrides)])
    return normalized[0]


def test_dedup_is_deterministic_and_preserves_first_record():
    records = [raw_review(id="first"), raw_review(id="duplicate")]

    normalized, step = NormalizeAndTranslateAgent().run(records)

    assert [review["id"] for review in normalized] == ["first"]
    assert step.output["duplicates_removed"] == 1
    assert step.failures[0]["code"] == "duplicate_review"
    assert step.failures[0]["kept_record_id"] == "first"
    assert step.failures[0]["match_type"] == "exact"


def test_near_duplicate_detection_is_scoped_to_the_same_entity():
    original_text = "시술 전후 차이가 매우 큽니다. 회복도 빨랐고 의사 상담도 꼼꼼했어요."
    near_duplicate_text = f"{original_text} 정말"
    records = [
        raw_review(id="first", review_text=original_text),
        raw_review(id="near", review_text=near_duplicate_text),
        raw_review(id="other-clinic", clinic_name="한강성형외과", review_text=near_duplicate_text),
    ]

    normalized, step = NormalizeAndTranslateAgent().run(records)

    assert near_duplicate_similarity(original_text, near_duplicate_text) >= 0.9
    assert [review["id"] for review in normalized] == ["first", "other-clinic"]
    assert step.failures[0]["match_type"] == "near"


def test_normalization_handles_unicode_spacing_and_alias_case():
    assert normalize_clinic("  서울뷰티   Medical ") == "서울뷰티 메디컬"
    assert normalize_procedure("Double-Eyelid") == "double_eyelid"
    assert clean_text_for_dedupe("  시   술  전후 ") == clean_text_for_dedupe("시술전후!")


def test_translation_marks_unknown_korean_for_model_review():
    translated = translate_review("좋아요")

    assert translated.text == "좋아요"
    assert translated.status == "requires_model"


def test_parse_date_normalizes_naive_and_offset_timestamps_to_utc():
    assert parse_date("2026-06-10T10:00:00") == "2026-06-10T10:00:00Z"
    assert parse_date("2026-06-10T15:30:00+05:30") == "2026-06-10T10:00:00Z"
    assert parse_date("not-a-date") is None


def test_trust_score_uses_evidence_not_sentiment_rating():
    evidence = normalized_review()
    high_rating_score, high_flags = score_review({**evidence, "rating": 5})
    low_rating_score, low_flags = score_review({**evidence, "rating": 1})

    assert high_rating_score == low_rating_score == 100.0
    assert high_flags == low_flags == {"verified_clinic": True, "verified_surgeon": True}


def test_validate_filters_bad_rows_with_structured_reasons():
    bad = normalized_review(id="bad", rating=6, created_at="bad-date", procedure="라식")
    good = normalized_review(id="good", rating=4)

    validated, step = ValidateAndTrustAgent().run([bad, good])

    assert [review["id"] for review in validated] == ["good"]
    assert step.failures == [
        {
            "code": "invalid_record",
            "record_id": "bad",
            "reasons": ["bad_date", "invalid_rating", "procedure_out_of_scope"],
        }
    ]


def test_collect_quarantines_malformed_json_without_stopping(tmp_path):
    input_path = tmp_path / "reviews.jsonl"
    input_path.write_text(
        '{"id":"valid","source":"naver"}\nnot-json\n["not", "an", "object"]\n',
        encoding="utf-8",
    )

    records, step = CollectAgent().run(input_path)

    assert [record["id"] for record in records] == ["valid"]
    assert step.input_count == 3
    assert step.output_count == 1
    assert [failure["code"] for failure in step.failures] == ["invalid_json", "invalid_json"]


def test_pipeline_publishes_valid_json_complete_trace_and_summary(tmp_path):
    input_path = tmp_path / "reviews.jsonl"
    input_path.write_text(
        "\n".join(json.dumps(raw_review(id=f"review-{index}"), ensure_ascii=False) for index in range(2))
        + "\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "output"

    report = run_pipeline(input_path, outdir, "test-run")

    curated = json.loads((outdir / "test-run-curated.json").read_text(encoding="utf-8"))
    trace = json.loads((outdir / "test-run-run.json").read_text(encoding="utf-8"))
    with (outdir / "test-run-summary.csv").open(encoding="utf-8", newline="") as stream:
        summary = list(csv.DictReader(stream))

    assert isinstance(curated, list)
    assert len(curated) == 1
    assert [step["step"] for step in trace["steps"]] == [
        "collect",
        "normalize_translate",
        "validate_trust",
        "publish",
    ]
    assert trace["input_sha256"] == report["input_sha256"]
    assert trace["status"] == "completed_with_rejections"
    assert summary[0]["count"] == "1"


@pytest.mark.parametrize("unsafe_name", ["../escape", "/absolute", "has space", "", "a" * 65])
def test_run_name_rejects_unsafe_output_paths(unsafe_name):
    with pytest.raises(ValueError):
        validate_run_name(unsafe_name)


def test_repository_fixture_runs_end_to_end(tmp_path):
    fixture = Path("data/raw_reviews.jsonl")

    report = run_pipeline(fixture, tmp_path, "fixture")

    steps = {step["step"]: step for step in report["steps"]}
    assert steps["collect"]["output_count"] == 8
    assert steps["normalize_translate"]["output_count"] == 7
    assert steps["validate_trust"]["output_count"] == 6
    assert steps["publish"]["output_count"] == 6
