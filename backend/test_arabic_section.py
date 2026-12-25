import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook
from pypdf import PdfReader

import server
from server import (
    SCHOOL_SECTION_ARABIC,
    SCHOOL_SECTION_INTERNATIONAL,
    arabic_educational_stage_for_grade,
    arabic_exam_raw_max_for_grade,
    validate_arabic_exam_raw_max_override,
    arabic_score_summary,
    arabic_weekly_continuous_summary,
    classify_arabic_quarter_total,
    classify_arabic_weekly_total,
    build_arabic_grading_payload,
    ClassBase,
    ClassUpdate,
    clear_arabic_class_grades,
    classify_legacy_arabic_practical,
    create_class,
    generate_arabic_grades_excel,
    generate_arabic_grades_pdf,
    school_section_query,
    parse_class_name,
    migrate_arabic_class_metadata,
    update_class,
    validate_arabic_exam_values,
)
from test_arabic_import import _matches


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)

    def sort(self, *_args):
        return self

    async def to_list(self, limit):
        return [dict(row) for row in self.rows[:limit]]

    def __aiter__(self):
        self._index = 0
        return self

    async def __anext__(self):
        if self._index >= len(self.rows):
            raise StopAsyncIteration
        row = dict(self.rows[self._index])
        self._index += 1
        return row


class _Collection:
    def __init__(self, rows=()):
        self.rows = [dict(row) for row in rows]

    def find(self, query=None, projection=None):
        rows = [row for row in self.rows if _matches(row, query or {})]
        if projection:
            included = [key for key, value in projection.items() if value and key != "_id"]
            if included:
                rows = [{key: row[key] for key in included if key in row} for row in rows]
            elif projection.get("_id") == 0:
                rows = [{key: value for key, value in row.items() if key != "_id"} for row in rows]
        return _Cursor(rows)

    async def update_one(self, query, update):
        for row in self.rows:
            if _matches(row, query):
                row.update(update.get("$set", {}))
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    async def find_one(self, query, projection=None):
        for row in self.rows:
            if _matches(row, query):
                result = dict(row)
                if projection and projection.get("_id") == 0:
                    result.pop("_id", None)
                return result
        return None

    async def find_one_and_update(self, query, update, return_document=None):
        for row in self.rows:
            if _matches(row, query):
                row.update(update.get("$set", {}))
                return dict(row)
        return None

    async def delete_many(self, query):
        before = len(self.rows)
        self.rows = [row for row in self.rows if not _matches(row, query)]
        return SimpleNamespace(deleted_count=before - len(self.rows))


def test_best_theory_carries_20_and_the_practical_carries_40():
    result = arabic_score_summary(
        {"theory_test_1": 11, "theory_test_2": 13, "practical_test": 12}, exam_raw_max=15
    )
    assert result["best_theory_raw"] == 13
    assert result["best_theory_weighted"] == pytest.approx(13 / 15 * 20)
    assert result["practical_weighted"] == 32
    assert result["tests_total"] == pytest.approx(13 / 15 * 20 + 32)


def test_primary_out_of_10_simply_doubles_the_better_theory_attempt():
    result = arabic_score_summary(
        {"theory_test_1": 8, "theory_test_2": 10, "practical_test": 9}, exam_raw_max=10
    )
    assert result["best_theory_raw"] == 10
    assert result["best_theory_weighted"] == 20
    assert result["practical_weighted"] == 36
    assert result["tests_total"] == 56


def test_middle_secondary_uses_raw_max_20_without_early_rounding():
    result = arabic_score_summary(
        {"theory_test_1": 14, "theory_test_2": 17, "practical_test": 18}, exam_raw_max=20
    )
    assert result["best_theory_raw"] == 17
    assert result["best_theory_weighted"] == 17
    assert result["practical_weighted"] == 36
    assert result["tests_total"] == 53


@pytest.mark.parametrize(
    ("theory_1", "theory_2", "expected"),
    [(10, 13, 13), (15, 12, 15), (0, 8, 8), (0, None, 0), (None, 11, 11), (None, None, None)],
)
def test_best_theory_preserves_zero_and_null(theory_1, theory_2, expected):
    result = arabic_score_summary(
        {"theory_test_1": theory_1, "theory_test_2": theory_2}, exam_raw_max=15
    )
    assert result["best_theory_raw"] == expected


def test_completion_requires_all_three_attempts_but_allows_provisional_total():
    result = arabic_score_summary(
        {"performance_tasks": 10, "theory_test_1": 0, "theory_test_2": None, "practical_test": None},
        exam_raw_max=15,
    )
    assert result["quarter_total"] == 10
    assert result["test_completion"] == {
        "theory_test_1": True,
        "theory_test_2": False,
        "practical_test": False,
    }
    assert result["test_completion_count"] == 1
    assert result["all_tests_completed"] is False

    complete_zero = arabic_score_summary(
        {"theory_test_1": 0, "theory_test_2": 0, "practical_test": 0}, exam_raw_max=15
    )
    assert complete_zero["all_tests_completed"] is True
    assert complete_zero["tests_total"] == 0
    assert complete_zero["quarter_total"] == 0


def test_arabic_blank_quarter_stays_no_data():
    result = arabic_score_summary({})
    assert result["quarter_total"] is None
    assert result["has_grades"] is False
    assert result["test_completion_count"] == 0


def test_clear_arabic_grades_is_limited_to_one_class_and_one_period():
    fake_db = SimpleNamespace(
        classes=_Collection([
            {"id": "c4a", "name": "رابع أ", "school_section": "arabic", "academic_year": "2026-2027"},
            {"id": "c4b", "name": "رابع ب", "school_section": "arabic", "academic_year": "2026-2027"},
        ]),
        students=_Collection([
            {"id": "s1", "class_id": "c4a", "school_section": "arabic", "academic_year": "2026-2027"},
            {"id": "s2", "class_id": "c4b", "school_section": "arabic", "academic_year": "2026-2027"},
        ]),
        arabic_quarter_scores=_Collection([
            {"id": "delete", "student_id": "s1", "academic_year": "2026-2027", "semester": 1, "quarter": 1},
            {"id": "keep-second-period", "student_id": "s1", "academic_year": "2026-2027", "semester": 1, "quarter": 2},
            {"id": "keep-term", "student_id": "s1", "academic_year": "2026-2027", "semester": 2, "quarter": 1},
            {"id": "keep-class", "student_id": "s2", "academic_year": "2026-2027", "semester": 1, "quarter": 1},
        ]),
    )
    teacher = {"id": "t1", "role_name": "Teacher", "assigned_class_ids": ["c4a"]}
    with patch.object(server, "db", fake_db), patch.object(server, "log_user_action", AsyncMock()):
        result = asyncio.run(clear_arabic_class_grades("2026-2027", 1, 1, "c4a", teacher))
    assert result["grades_deleted"] == 1
    assert result["students_in_scope"] == 1
    assert {row["id"] for row in fake_db.arabic_quarter_scores.rows} == {"keep-second-period", "keep-term", "keep-class"}

    with patch.object(server, "db", fake_db), patch.object(server, "log_user_action", AsyncMock()), pytest.raises(HTTPException) as error:
        asyncio.run(clear_arabic_class_grades("2026-2027", 1, 1, "c4b", teacher))
    assert error.value.status_code == 403
    assert error.value.detail == "arabic_grade_clear_forbidden"


def test_stage_is_derived_from_canonical_class_grade():
    assert arabic_educational_stage_for_grade(4) == "primary"
    assert arabic_exam_raw_max_for_grade(6) == 20
    assert arabic_educational_stage_for_grade(7) == "middle"
    assert arabic_exam_raw_max_for_grade(9) == 20
    assert arabic_educational_stage_for_grade(10) == "secondary"
    assert arabic_exam_raw_max_for_grade(12) == 20
    with pytest.raises(ValueError):
        arabic_exam_raw_max_for_grade(None)


def test_exam_raw_max_override_applies_only_to_middle_and_secondary():
    # Primary is always /20 and ignores any override, whatever a stray value was.
    assert arabic_exam_raw_max_for_grade(4, override=20) == 20
    assert arabic_exam_raw_max_for_grade(4, override=15) == 20
    # Middle/secondary default to /20 unless the class has an explicit /15 override.
    assert arabic_exam_raw_max_for_grade(8, override=None) == 20
    assert arabic_exam_raw_max_for_grade(8, override=15) == 15
    assert arabic_exam_raw_max_for_grade(8, override=20) == 20
    assert arabic_exam_raw_max_for_grade(11, override=15) == 15
    # An invalid/unrecognized override value falls back to the default rather than propagating garbage.
    assert arabic_exam_raw_max_for_grade(8, override=17) == 20


def test_exam_raw_max_override_validation():
    # Primary cannot carry an override at all.
    with pytest.raises(HTTPException) as error:
        validate_arabic_exam_raw_max_override(4, 15)
    assert error.value.status_code == 422
    # Middle/secondary override must be exactly 15 or 20.
    with pytest.raises(HTTPException) as error:
        validate_arabic_exam_raw_max_override(8, 17)
    assert error.value.status_code == 422
    assert validate_arabic_exam_raw_max_override(8, 15) == 15
    assert validate_arabic_exam_raw_max_override(11, 20) == 20
    assert validate_arabic_exam_raw_max_override(8, None) is None


@pytest.mark.parametrize(
    ("name", "grade", "section"),
    [
        ("رابع أ", 4, "A"), ("رابع ب", 4, "B"), ("خامس أ", 5, "A"),
        ("سادس ب", 6, "B"), ("الصف الحادي عشر أ", 11, "A"), ("٤A", 4, "A"),
    ],
)
def test_arabic_class_names_resolve_canonical_grade_and_section(name, grade, section):
    assert parse_class_name(name) == {"grade": grade, "section": section}


def test_empty_arabic_roster_loads_even_when_legacy_class_name_is_unresolved():
    fake_db = SimpleNamespace(
        classes=_Collection([{
            "_id": "mongo-c1", "id": "c1", "name": "حلقة الحاسب", "grade": None,
            "section": None, "school_section": "arabic", "academic_year": "2026-2027",
        }]),
        students=_Collection(),
        arabic_quarter_scores=_Collection(),
        arabic_weekly_scores=_Collection(),
    )
    with patch.object(server, "db", fake_db):
        payload = asyncio.run(build_arabic_grading_payload(
            "2026-2027", 1, 1, None, {"id": "admin", "role_name": "Admin"},
        ))
    assert payload["total_students"] == 0
    assert payload["class_breakdown"][0]["student_count"] == 0
    assert payload["configuration_issues"] == [{
        "code": "arabic_class_grade_required", "class_id": "c1", "class_name": "حلقة الحاسب",
    }]


def test_arabic_report_payload_can_focus_one_authorized_student():
    fake_db = SimpleNamespace(
        classes=_Collection([{
            "id": "c1", "name": "رابع أ", "grade": 4, "section": "A",
            "school_section": "arabic", "academic_year": "2026-2027",
        }]),
        students=_Collection([
            {"id": "s1", "full_name": "طالب أول", "class_id": "c1", "class_name": "رابع أ", "school_section": "arabic", "academic_year": "2026-2027"},
            {"id": "s2", "full_name": "طالب ثان", "class_id": "c1", "class_name": "رابع أ", "school_section": "arabic", "academic_year": "2026-2027"},
        ]),
        arabic_quarter_scores=_Collection([{
            "student_id": "s2", "academic_year": "2026-2027", "semester": 1, "quarter": 1,
            "school_section": "arabic", "theory_test_1": 12, "theory_test_2": 13, "practical_test": 14,
        }]),
        arabic_weekly_scores=_Collection(),
    )
    with patch.object(server, "db", fake_db):
        payload = asyncio.run(build_arabic_grading_payload(
            "2026-2027", 1, 1, "c1", {"id": "admin", "role_name": "Admin"}, student_id="s2",
        ))
    assert payload["total_students"] == 1
    assert payload["students"][0]["id"] == "s2"
    assert payload["selected_student_id"] == "s2"
    assert payload["selected_student_name"] == "طالب ثان"


def test_arabic_class_metadata_migration_repairs_only_unambiguous_legacy_names():
    classes = _Collection([
        {"_id": "m1", "id": "c1", "name": "رابع أ", "grade": None, "section": "رابع أ", "school_section": "arabic"},
        {"_id": "m2", "id": "c2", "name": "حلقة الحاسب", "grade": None, "section": None, "school_section": "arabic"},
    ])
    with patch.object(server, "db", SimpleNamespace(classes=classes)):
        result = asyncio.run(migrate_arabic_class_metadata())
    assert result == {"examined": 2, "updated": 1, "unresolved": 1}
    assert classes.rows[0]["grade"] == 4 and classes.rows[0]["section"] == "A"
    assert classes.rows[1]["grade"] is None


def test_new_arabic_class_requires_resolvable_positive_grade():
    with patch.object(server, "db", SimpleNamespace(classes=_Collection())), pytest.raises(HTTPException) as error:
        asyncio.run(create_class(
            ClassBase(name="حلقة الحاسب", school_section="arabic", academic_year="2026-2027"),
            {"id": "admin", "role_name": "Admin"},
        ))
    assert error.value.status_code == 422
    assert error.value.detail == "arabic_class_grade_required"


def test_renaming_arabic_class_to_unparseable_name_preserves_existing_grade():
    classes = _Collection([{
        "id": "c1", "name": "رابع أ", "grade": 4, "section": "A",
        "school_section": "arabic", "academic_year": "2026-2027",
    }])
    with patch.object(server, "db", SimpleNamespace(classes=classes)):
        result = asyncio.run(update_class("c1", ClassUpdate(name="حلقة الحاسب")))
    assert result["name"] == "حلقة الحاسب"
    assert result["grade"] == 4


def test_unresolved_arabic_class_with_students_returns_stable_configuration_error():
    fake_db = SimpleNamespace(
        classes=_Collection([{
            "id": "c1", "name": "حلقة الحاسب", "grade": None, "section": None,
            "school_section": "arabic", "academic_year": "2026-2027",
        }]),
        students=_Collection([{
            "id": "s1", "full_name": "طالب تجريبي", "class_id": "c1", "class_name": "حلقة الحاسب",
            "school_section": "arabic", "academic_year": "2026-2027",
        }]),
        arabic_quarter_scores=_Collection(),
        arabic_weekly_scores=_Collection(),
    )
    with patch.object(server, "db", fake_db), pytest.raises(HTTPException) as error:
        asyncio.run(build_arabic_grading_payload(
            "2026-2027", 1, 1, None, {"id": "admin", "role_name": "Admin"},
        ))
    assert error.value.status_code == 409
    assert error.value.detail == "arabic_class_grade_required"


def test_stage_specific_raw_validation_rejects_scores_above_maximum():
    validate_arabic_exam_values({"theory_test_1": 15, "practical_test": 0}, 15)
    validate_arabic_exam_values({"theory_test_2": 20, "practical_test": 20}, 20)
    with pytest.raises(ValueError):
        validate_arabic_exam_values({"theory_test_1": 15.5}, 15)


def test_legacy_practical_migration_only_maps_unambiguous_values():
    assert classify_legacy_arabic_practical({"practical_test_1": 12}) == {
        "status": "migrated_unambiguous", "practical_test": 12
    }
    assert classify_legacy_arabic_practical({"practical_test_1": 8, "practical_test_2": 8}) == {
        "status": "migrated_unambiguous", "practical_test": 8
    }
    assert classify_legacy_arabic_practical({"practical_test_1": 8, "practical_test_2": 12}) == {
        "status": "manual_review", "practical_test": None
    }
    assert classify_legacy_arabic_practical({
        "practical_test_1": 8, "practical_test_2": 12, "practical_test": 10,
        "legacy_migration_status": "manual_review",
    }) == {"status": "resolved_manual_review", "practical_test": 10}


def test_section_and_academic_year_filters_keep_scopes_isolated():
    international = school_section_query(SCHOOL_SECTION_INTERNATIONAL, "2026-2027")
    arabic_2026 = school_section_query(SCHOOL_SECTION_ARABIC, "2026-2027")
    arabic_2027 = school_section_query(SCHOOL_SECTION_ARABIC, "2027-2028")
    assert {"school_section": {"$exists": False}} in international["$and"][0]["$or"]
    assert arabic_2026 != arabic_2027
    assert arabic_2026 == {
        "$and": [
            {"school_section": SCHOOL_SECTION_ARABIC},
            {"$or": [{"academic_year": "2026-2027"}]},
        ]
    }


def test_quarters_remain_independent_inputs():
    q1 = arabic_score_summary({"theory_test_1": 15, "practical_test": 15}, 15)
    q2 = arabic_score_summary({"theory_test_1": 5, "practical_test": 5}, 15)
    assert q1["tests_total"] == 60
    assert q2["tests_total"] == 20


def test_arabic_weekly_average_uses_entered_weeks_and_keeps_zero_as_data():
    summary = arabic_weekly_continuous_summary([
        {"week_number": 1, "performance_tasks": 10, "participation": 10, "interaction": 10, "attendance": 10},
        {"week_number": 2, "performance_tasks": 0, "participation": 0, "interaction": 0, "attendance": 0},
        {"week_number": 3, "performance_tasks": None, "participation": None, "interaction": None, "attendance": None},
    ])
    assert summary["continuous_total"] == 20
    assert summary["weeks_with_scores"] == 2


def test_arabic_performance_bands_scale_international_thresholds():
    assert classify_arabic_weekly_total(40) == "on_level"
    assert classify_arabic_weekly_total(30) == "approach"
    assert classify_arabic_weekly_total(20) == "below"
    assert classify_arabic_weekly_total(None) == "no_data"
    assert classify_arabic_quarter_total(92) == "on_level"
    assert classify_arabic_quarter_total(86) == "approach"
    assert classify_arabic_quarter_total(85.99) == "below"


def test_arabic_pdf_and_excel_exports_render_new_model_rows():
    payload = {
        "academic_year": "2026-2027", "semester": 1, "quarter": 1, "display_quarter": 1,
        "tests_completed": 3, "tests_missing": 0,
        "students": [{
            "full_name": "محمد أحمد", "class_name": "رابع أ", "has_grades": True,
            "exam_raw_max": 10, "theory_test_1": 8, "theory_test_2": 9, "practical_test": 9,
            "continuous_total": 40, "best_theory_weighted": 18, "practical_weighted": 36,
            "tests_total": 54, "quarter_total": 94, "test_completion_count": 3,
        }],
    }
    pdf = generate_arabic_grades_pdf(payload, "ar")
    pdf_en = generate_arabic_grades_pdf(payload, "en")
    excel = generate_arabic_grades_excel(payload, "ar")
    assert pdf.startswith(b"%PDF") and len(pdf) > 2000
    assert len(PdfReader(io.BytesIO(pdf)).pages) >= 4
    assert pdf_en.startswith(b"%PDF") and len(pdf_en) > 2000
    assert excel.startswith(b"PK") and len(excel) > 2000
    headers = [cell.value for cell in next(load_workbook(io.BytesIO(excel)).active.iter_rows())]
    assert "متوسط أعمال السنة /40" in headers
    assert "درجة العملي /10" in headers
    assert all("العملي 1" not in str(header) and "العملي 2" not in str(header) for header in headers)


class _ScopeCursor:
    """Evaluates just the two aggregation stages arabic_scopes_holding_marks uses."""

    def __init__(self, rows, pipeline):
        self.rows, self.pipeline = rows, pipeline

    @staticmethod
    def _matches(row, match):
        for key, condition in match.items():
            if key == "$or":
                if not any(
                    row.get(field) is not None
                    for clause in condition
                    for field in clause
                ):
                    return False
            elif isinstance(condition, dict) and "$in" in condition:
                if row.get(key) not in condition["$in"]:
                    return False
            elif row.get(key) != condition:
                return False
        return True

    async def to_list(self, _limit):
        match = self.pipeline[0]["$match"]
        groups = {}
        for row in self.rows:
            if self._matches(row, match):
                key = (row.get("semester"), row.get("quarter"))
                groups.setdefault(key, set()).add(row["student_id"])
        return [
            {"_id": {"semester": semester, "quarter": quarter}, "students": sorted(ids)}
            for (semester, quarter), ids in groups.items()
        ]


class _ScopeCollection:
    def __init__(self, rows):
        self.rows = rows

    def aggregate(self, pipeline):
        return _ScopeCursor(self.rows, pipeline)


def _scope_db(quarter_rows, weekly_rows):
    return SimpleNamespace(
        arabic_quarter_scores=_ScopeCollection(quarter_rows),
        arabic_weekly_scores=_ScopeCollection(weekly_rows),
    )


def _arabic_row(student_id, semester, quarter, **fields):
    return {
        "student_id": student_id, "academic_year": "2026-2027",
        "school_section": "arabic", "semester": semester, "quarter": quarter, **fields,
    }


def test_empty_quarter_reports_where_the_marks_actually_are(monkeypatch):
    """An unmarked quarter looks exactly like lost data, so it has to name the
    quarter that does hold the marks."""
    monkeypatch.setattr(server, "db", _scope_db(
        quarter_rows=[
            _arabic_row("s1", 1, 1, theory_test_1=8),
            _arabic_row("s2", 1, 1, practical_test=9),
            _arabic_row("s3", 2, 2, theory_test_2=7),
            # Created then cleared: every mark is null, so this quarter holds nothing.
            _arabic_row("s1", 1, 2, theory_test_1=None, theory_test_2=None, practical_test=None),
        ],
        weekly_rows=[_arabic_row("s3", 1, 1, participation=6)],
    ))
    found = asyncio.run(server.arabic_scopes_holding_marks(["s1", "s2", "s3"], "2026-2027"))
    assert found == [
        {"semester": 1, "quarter": 1, "display_quarter": 1, "student_count": 3},
        {"semester": 2, "quarter": 2, "display_quarter": 4, "student_count": 1},
    ]


def test_scope_lookup_ignores_other_years_and_other_students(monkeypatch):
    monkeypatch.setattr(server, "db", _scope_db(
        quarter_rows=[
            _arabic_row("s1", 1, 1, theory_test_1=8) | {"academic_year": "2025-2026"},
            _arabic_row("stranger", 1, 2, theory_test_1=8),
        ],
        weekly_rows=[],
    ))
    assert asyncio.run(server.arabic_scopes_holding_marks(["s1"], "2026-2027")) == []
