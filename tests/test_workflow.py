from pathlib import Path

from src.gangnam_workflow import NormalizeAndTranslateAgent, ValidateAndTrustAgent, clean_text_for_dedupe


def test_dedup_is_idempotent():
    records = [
        {"id": "a", "clinic_name": "서울뷰티 메디컬", "surgeon": "김민수 원장", "procedure": "쌍꺼풀", "review_text": "좋아요", "rating": 5, "source": "naver", "created_at": "2026-06-10T10:00:00", "has_photos": True},
        {"id": "b", "clinic_name": "서울뷰티 메디컬", "surgeon": "김민수 원장", "procedure": "쌍꺼풀", "review_text": "좋아요", "rating": 5, "source": "naver", "created_at": "2026-06-10T10:00:00", "has_photos": True},
    ]
    normalized, _ = NormalizeAndTranslateAgent().run(records)
    assert len(normalized) == 1


def test_validate_filters_bad_scores_and_dates():
    records = [
        {"id": "a", "clinic_name": "서울뷰티 메디컬", "surgeon": "김민수 원장", "procedure_canonical": "botox", "rating": 6, "source": "naver", "created_at": "2026-06-10T10:00:00", "review_text_ko": "x"},
        {"id": "b", "clinic_name": "서울뷰티 메디컬", "surgeon": "김민수 원장", "procedure_canonical": "botox", "rating": 4, "source": "naver", "created_at": "bad-date", "review_text_ko": "x"},
        {"id": "c", "clinic_name": "서울뷰티 메디컬", "surgeon": "김민수 원장", "procedure_canonical": "botox", "rating": 4, "source": "naver", "created_at": "2026-06-10T10:00:00", "review_text_ko": "x"},
    ]
    validated, _ = ValidateAndTrustAgent().run(records)
    assert len(validated) == 1
    assert validated[0]["trust_score"] >= 0


def test_normalization_for_dedupe_uses_cleaner():
    assert clean_text_for_dedupe("  시   술  전후 ") == clean_text_for_dedupe("시술전후!")
