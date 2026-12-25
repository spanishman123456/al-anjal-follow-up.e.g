import asyncio
import io
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from openpyxl import Workbook, load_workbook

import server
from score_sheet import (
    REFERENCE_HEADERS,
    ScoreSheetError,
    build_reference_score_workbook,
    match_score_rows,
    read_score_sheet,
)


def score_file(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(REFERENCE_HEADERS)
    for name, score, level in rows:
        sheet.append([name, "بيانات مظللة لا تستورد", level, score, 0.5, "مظلل", "مظلل", 45, "مظلل", "مظلل", "مظلل"])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_reads_only_student_and_submission_grade_and_matches_normalized_arabic():
    parsed = read_score_sheet(score_file([("أحمد علي", "٤٫٥", "4A")]), "scores.xlsx")
    assert parsed["rows"] == [{"row": 2, "name": "أحمد علي", "raw_score": "٤٫٥", "student_number": ""}]
    summary, matches = match_score_rows(
        parsed["rows"],
        [{"id": "s1", "full_name": "احمد على", "quiz1": 2}],
        lambda _student: 5,
        lambda student: student.get("quiz1"),
    )
    assert summary["matched_count"] == 1
    assert summary["overwrite_count"] == 1
    assert matches[0]["score"] == 4.5


def test_reads_submission_mark_header_variant():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Student Name", "Submission Mark"])
    sheet.append(["Test Student", 27])
    output = io.BytesIO()
    workbook.save(output)
    parsed = read_score_sheet(output.getvalue(), "scores.xlsx")
    assert parsed["rows"] == [{"row": 2, "name": "Test Student", "raw_score": 27, "student_number": ""}]


def test_reads_newer_arabic_export_headers_and_identity_column():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["رقم الهوية", "الاسم الكامل", "وقت التسليم", "الدرجة", "الفصل"])
    sheet.append([1182751840, "أسامه أيوب آل بن عبد", "2026-09-16 09:41:35", 9, "أ"])
    output = io.BytesIO()
    workbook.save(output)
    parsed = read_score_sheet(output.getvalue(), "scores.xlsx")
    assert parsed["rows"] == [{
        "row": 2, "name": "أسامه أيوب آل بن عبد", "raw_score": 9, "student_number": "1182751840",
    }]


def test_identity_number_matches_even_when_the_name_is_spelled_differently():
    rows = [{"row": 2, "name": "عبدالمحسن Ahmed Almulhim", "raw_score": 8, "student_number": "1183693976"}]
    roster = [{"id": "s1", "full_name": "عبدالمحسن أحمد الملحم", "student_number": "1183693976"}]
    summary, matches = match_score_rows(rows, roster, lambda _student: 10, lambda _student: None)
    assert summary["matched_count"] == 1
    assert matches[0]["student_id"] == "s1"


def test_identity_number_separates_two_students_sharing_a_name():
    rows = [
        {"row": 2, "name": "محمد الملحم", "raw_score": 7, "student_number": "111"},
        {"row": 3, "name": "محمد الملحم", "raw_score": 9, "student_number": "222"},
    ]
    roster = [
        {"id": "a", "full_name": "محمد الملحم", "student_number": "111"},
        {"id": "b", "full_name": "محمد الملحم", "student_number": "222"},
    ]
    summary, matches = match_score_rows(rows, roster, lambda _student: 10, lambda _student: None)
    # Without the identity number both rows would collide as duplicates and be dropped.
    assert summary["matched_count"] == 2
    assert {m["student_id"]: m["score"] for m in matches} == {"a": 7.0, "b": 9.0}


def test_matches_student_by_alt_full_name_when_primary_name_differs():
    rows = read_score_sheet(score_file([("احمد عبدالمنعم الماجد", 4, "6A")]), "scores.xlsx")["rows"]
    roster = [{"id": "s1", "full_name": "AHMED ABDELMONEIM ELMAGED", "alt_full_name": "احمد عبدالمنعم الماجد"}]
    summary, matches = match_score_rows(rows, roster, lambda _student: 5, lambda _student: None)
    assert summary["matched_count"] == 1
    assert matches[0]["student_id"] == "s1"


def test_duplicate_ambiguous_blank_and_out_of_range_rows_are_not_applied():
    rows = [
        {"row": 2, "name": "Duplicate", "raw_score": 4},
        {"row": 3, "name": "Duplicate", "raw_score": 3},
        {"row": 4, "name": "Same Name", "raw_score": 2},
        {"row": 5, "name": "Blank", "raw_score": None},
        {"row": 6, "name": "Too High", "raw_score": 6},
    ]
    roster = [
        {"id": "d", "full_name": "Duplicate"},
        {"id": "a1", "full_name": "Same Name"},
        {"id": "a2", "full_name": "Same Name"},
        {"id": "b", "full_name": "Blank"},
        {"id": "h", "full_name": "Too High"},
    ]
    summary, matches = match_score_rows(rows, roster, lambda _student: 5, lambda _student: None)
    assert matches == []
    assert summary["duplicate_count"] == 2
    assert summary["ambiguous_count"] == 1
    assert summary["blank_score_count"] == 1
    assert summary["invalid_count"] == 1
    assert summary["invalid_rows"][0]["reason"] == "score_sheet_score_out_of_range"


def test_reference_export_has_exact_columns_order_and_shading():
    content = build_reference_score_workbook([{
        "student_name": "طالب تجريبي",
        "teacher_name": "معلم تجريبي",
        "level": "4A",
        "score": 4,
        "percentage": 0.8,
        "corrected": "تم التصحيح",
        "test_name": "اختبار",
    }])
    sheet = load_workbook(io.BytesIO(content)).active
    assert [cell.value for cell in sheet[1]] == REFERENCE_HEADERS
    assert [sheet.cell(2, column).value for column in range(1, 6)] == ["طالب تجريبي", "معلم تجريبي", "4A", 4, 0.8]
    assert sheet["B1"].fill.fgColor.rgb.endswith("D9D9D9")
    assert sheet["F1"].fill.fgColor.rgb.endswith("D9D9D9")
    assert sheet["A1"].fill.fgColor.rgb.endswith("FFFFFF")
    assert sheet.sheet_view.rightToLeft is True


class FakeCollection:
    def __init__(self):
        self.operations = []

    async def find_one(self, _query, _projection=None):
        return {"id": "w1", "semester": 1, "quarter": 1, "number": 1}

    async def bulk_write(self, operations, ordered=False):
        assert ordered is False
        self.operations.extend(operations)


def test_international_route_writes_only_selected_quiz_and_rejects_practical(monkeypatch):
    weeks = FakeCollection()
    scores = FakeCollection()
    monkeypatch.setattr(server, "db", SimpleNamespace(weeks=weeks, student_scores=scores))

    async def fake_students(**_kwargs):
        return [{"id": "s1", "full_name": "Test Student", "quiz1": 1, "chapter_test1_practical": 9}]

    async def fake_log(*_args, **_kwargs):
        return None

    monkeypatch.setattr(server, "get_students", fake_students)
    monkeypatch.setattr(server, "log_user_action", fake_log)
    content = score_file([("Test Student", 4, "4A")])
    user = {"id": "admin", "role_name": "Admin"}

    preview = asyncio.run(server.import_score_sheet(
        file=UploadFile(filename="scores.xlsx", file=io.BytesIO(content)),
        context="international_quiz", target="quiz1", apply=False, week_id="w1",
        academic_year="2026-2027", semester=1, quarter=1, class_id=None, current_user=user,
    ))
    assert preview["matched_count"] == 1 and scores.operations == []

    result = asyncio.run(server.import_score_sheet(
        file=UploadFile(filename="scores.xlsx", file=io.BytesIO(content)),
        context="international_quiz", target="quiz1", apply=True, week_id="w1",
        academic_year="2026-2027", semester=1, quarter=1, class_id=None, current_user=user,
    ))
    assert result["imported_count"] == 1
    update = scores.operations[0]._doc["$set"]
    assert update["quiz1"] == 4
    assert "quiz2" not in update and "chapter_test1_practical" not in update

    with pytest.raises(HTTPException) as error:
        asyncio.run(server.import_score_sheet(
            file=UploadFile(filename="scores.xlsx", file=io.BytesIO(content)),
            context="international_quiz", target="chapter_test1_practical", apply=True, week_id="w1",
            academic_year="2026-2027", semester=1, quarter=1, class_id=None, current_user=user,
        ))
    assert error.value.status_code == 422
    assert error.value.detail == "score_sheet_invalid_target"


def test_arabic_route_uses_student_raw_max_and_never_writes_practical(monkeypatch):
    arabic_scores = FakeCollection()

    class _NoRows:
        async def to_list(self, _limit):
            return []

    arabic_scores.find = lambda *_args, **_kwargs: _NoRows()
    monkeypatch.setattr(server, "db", SimpleNamespace(arabic_quarter_scores=arabic_scores))

    async def fake_payload(*_args, **_kwargs):
        return {"students": [{
            "id": "s1", "full_name": "طالب عربي", "exam_raw_max": 20, "educational_stage": "primary",
            "theory_test_1": 10, "theory_test_2": None, "practical_test": 19,
        }]}

    async def fake_log(*_args, **_kwargs):
        return None

    monkeypatch.setattr(server, "build_arabic_grading_payload", fake_payload)
    monkeypatch.setattr(server, "log_user_action", fake_log)
    content = score_file([("طالب عربي", 18, "السادس")])
    result = asyncio.run(server.import_score_sheet(
        file=UploadFile(filename="scores.xlsx", file=io.BytesIO(content)),
        context="arabic_theory", target="theory_test_2", apply=True, week_id=None,
        academic_year="2026-2027", semester=1, quarter=1, class_id=None,
        current_user={"id": "admin", "role_name": "Admin"},
    ))
    assert result["imported_count"] == 1
    update = arabic_scores.operations[0]._doc["$set"]
    assert update["theory_test_2"] == 18
    assert "theory_test_1" not in update and "practical_test" not in update

    with pytest.raises(HTTPException) as error:
        asyncio.run(server.import_score_sheet(
            file=UploadFile(filename="scores.xlsx", file=io.BytesIO(content)),
            context="arabic_theory", target="practical_test", apply=True, week_id=None,
            academic_year="2026-2027", semester=1, quarter=1, class_id=None,
            current_user={"id": "admin", "role_name": "Admin"},
        ))
    assert error.value.detail == "score_sheet_invalid_target"


def test_missing_required_headers_has_stable_error():
    workbook = Workbook()
    workbook.active.append(["اسم الطالب", "عمود آخر"])
    output = io.BytesIO()
    workbook.save(output)
    with pytest.raises(ScoreSheetError, match="score_sheet_missing_columns"):
        read_score_sheet(output.getvalue(), "bad.xlsx")


def test_student_update_carries_an_identity_number():
    """Identity numbers decide which student an imported row belongs to, and a
    roster enrolled without them can only gain them by editing, so the update
    model has to accept the field the create model already has."""
    payload = server.StudentUpdate(student_number="1173129469")
    assert payload.model_dump(exclude_unset=True) == {"student_number": "1173129469"}
