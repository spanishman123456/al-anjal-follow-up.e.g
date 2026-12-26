"""Two Arabic periods per semester, as in Noor, each out of 100 on its own."""
import asyncio
import copy
import io
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile
from mongomock_motor import AsyncMongoMockClient
from openpyxl import Workbook, load_workbook

import server

YEAR = "2026-2027"
ADMIN = {"id": "admin", "role_name": "Admin"}
WEEK = ("performance_tasks", "participation", "interaction", "attendance")


def run(coroutine):
    return asyncio.run(coroutine)


def week(student, number, value, semester=1):
    values = value if isinstance(value, dict) else {field: value for field in WEEK}
    return {
        "student_id": student, "academic_year": YEAR, "semester": semester,
        "quarter": 1 if number <= 9 else 2, "week_number": number, "school_section": "arabic", **values,
    }


def exams(student, quarter, semester=1, **fields):
    return {
        "student_id": student, "academic_year": YEAR, "semester": semester,
        "quarter": quarter, "school_section": "arabic", **fields,
    }


@pytest.fixture
def seed(monkeypatch):
    def build(weekly=(), quarterly=(), names=("أحمد علي سالم", "بدر خالد عمر", "تركي سعد فهد"), grade=4):
        db = AsyncMongoMockClient()["test"]

        async def fill():
            await db.classes.insert_one({"id": "c1", "name": "رابع أ", "grade": grade, "section": "A", "school_section": "arabic", "academic_year": YEAR})
            await db.students.insert_many([
                {"id": f"s{i}", "full_name": name, "class_id": "c1", "class_name": "رابع أ", "school_section": "arabic", "academic_year": YEAR, "sort_order": 100}
                for i, name in enumerate(names, start=1)
            ])
            if weekly:
                await db.arabic_weekly_scores.insert_many(copy.deepcopy(list(weekly)))
            if quarterly:
                await db.arabic_quarter_scores.insert_many(copy.deepcopy(list(quarterly)))

        run(fill())
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "log_user_action", AsyncMock())
        return db
    return build


def dump(db, name):
    return run(db[name].find({}, {"_id": 0}).to_list(1000))


def student(semester=1, sid="s1", quarter=1):
    payload = run(server.build_arabic_grading_payload(YEAR, semester, quarter, "c1", ADMIN))
    return next(row for row in payload["students"] if row["id"] == sid)


def save(updates, semester=1, scale=20, quarter=1, periods=2):
    return run(server.save_arabic_grades(server.ArabicQuarterScoresPayload(
        academic_year=YEAR, semester=semester, quarter=quarter, periods_per_semester=periods,
        primary_exam_raw_max=scale, updates=updates,
    ), ADMIN))


def save_week(number, updates, semester=1, quarter=1):
    return run(server.save_arabic_weekly_scores(server.ArabicWeeklyScoresPayload(
        academic_year=YEAR, semester=semester, quarter=quarter, week_number=number, updates=updates,
    ), ADMIN))


def test_marks_from_the_first_nine_weeks_keep_the_same_total(seed):
    db = seed(
        weekly=[week("s1", n, 9) for n in range(1, 10)],
        quarterly=[exams("s1", 1, theory_test_1=8, theory_test_2=9, practical_test=9.5)],
    )
    before = dump(db, "arabic_weekly_scores"), dump(db, "arabic_quarter_scores")
    row = student()
    # Old /10 marks double: 9 -> 18, 9.5 -> 19. Combined test: 19 -> 38/40. Weeks: 36/40.
    assert (row["continuous_total"], row["best_theory_weighted"], row["practical_weighted"]) == (36, 18, 38)
    assert row["quarter_total"] == 92
    assert (row["theory_test_1"], row["theory_test_2"], row["practical_test"]) == (16, 18, 19)
    assert (dump(db, "arabic_weekly_scores"), dump(db, "arabic_quarter_scores")) == before


def test_each_period_averages_only_its_own_weeks(seed):
    seed(weekly=[week("s1", 1, 10), week("s1", 9, 8), week("s1", 10, 2), week("s1", 19, 4)])
    assert (student(quarter=1)["continuous_total"], student(quarter=1)["weeks_with_scores"]) == (36, 2)
    assert (student(quarter=2)["continuous_total"], student(quarter=2)["weeks_with_scores"]) == (12, 2)
    weekly = run(server.get_arabic_weekly_scores(YEAR, 1, 1, 19, "c1", ADMIN))
    row = next(item for item in weekly["students"] if item["id"] == "s1")
    assert (row["week_total"], row["quarter_continuous_average"], weekly["quarter"]) == (16, 12, 2)
    assert weekly["week_numbers"] == list(range(10, 20))
    assert run(server.get_arabic_weekly_scores(YEAR, 1, 1, 9, "c1", ADMIN))["week_numbers"] == list(range(1, 10))


def test_blank_weeks_are_ignored_and_a_recorded_zero_counts(seed):
    seed(weekly=[week("s1", 1, 10), week("s1", 2, None), week("s1", 3, 0)])
    assert student()["continuous_total"] == 20
    assert student()["weeks_with_scores"] == 2


@pytest.mark.parametrize("semester", [1, 2])
def test_week_19_is_saved_and_read_in_both_semesters(seed, semester):
    db = seed()
    save_week(19, [{"student_id": "s1", "participation": 7}], semester=semester)
    stored = dump(db, "arabic_weekly_scores")
    assert [(r["semester"], r["quarter"], r["week_number"]) for r in stored] == [(semester, 2, 19)]
    assert student(semester, quarter=2)["continuous_total"] == 7
    assert student(semester, quarter=1)["continuous_total"] is None
    assert student(3 - semester, quarter=2)["continuous_total"] is None


def test_week_20_is_refused():
    with pytest.raises(ValueError):
        server.ArabicWeeklyScoresPayload(academic_year=YEAR, semester=1, week_number=20, updates=[])
    with pytest.raises(ValueError):
        server.arabic_quarter_for_week(20)


def test_an_older_page_cannot_create_a_second_copy_of_a_week(seed):
    db = seed(weekly=[week("s1", 3, 5)])
    save_week(3, [{"student_id": "s1", "participation": 9}], quarter=2)
    stored = dump(db, "arabic_weekly_scores")
    assert len(stored) == 1
    assert (stored[0]["participation"], stored[0]["interaction"]) == (9, 5)


def test_each_period_shows_only_its_own_tests(seed):
    seed(quarterly=[exams("s1", 1, theory_test_1=8), exams("s1", 2, practical_test=10)])
    first, second = student(quarter=1), student(quarter=2)
    assert (first["best_theory_weighted"], first["practical_weighted"]) == (16, None)
    assert (second["best_theory_weighted"], second["practical_weighted"]) == (None, 40)


def test_grading_the_second_period_never_touches_the_first(seed):
    db = seed(
        weekly=[week("s1", n, 9) for n in range(1, 10)] + [week("s1", n, 10) for n in range(10, 20)],
        quarterly=[exams("s1", 1, theory_test_1=8, theory_test_2=9, practical_test=9.5)],
    )
    first_before = student(quarter=1)
    stored_before = [r for r in dump(db, "arabic_quarter_scores") if r["quarter"] == 1]
    assert first_before["quarter_total"] == 92
    save([{"student_id": "s1", "theory_test_1": 19, "practical_test": 20}], quarter=2)
    save([{"student_id": "s1", "theory_test_1": None}], quarter=2)
    save([{"student_id": "s1", "theory_test_2": 19}], quarter=2)
    assert student(quarter=2)["quarter_total"] == 99
    assert student(quarter=1) == first_before
    assert [r for r in dump(db, "arabic_quarter_scores") if r["quarter"] == 1] == stored_before
    run(server.clear_arabic_class_grades(YEAR, 1, 2, "c1", ADMIN))
    assert student(quarter=1) == first_before
    assert student(quarter=2)["quarter_total"] == 40


def test_new_theory_is_out_of_20_beside_old_marks_out_of_10(seed):
    db = seed(quarterly=[exams("s1", 1, theory_test_1=9, practical_test=9)])
    save([{"student_id": "s1", "theory_test_2": 19}])
    stored = dump(db, "arabic_quarter_scores")[0]
    assert (stored["theory_test_1"], stored["practical_test"], stored["theory_test_2"]) == (9, 9, 19)
    assert stored["theory_test_2_raw_max"] == 20 and "theory_test_1_raw_max" not in stored
    row = student()
    assert (row["theory_test_1"], row["theory_test_2"], row["best_theory_weighted"]) == (18, 19, 19)
    assert (row["practical_test"], row["exam_raw_max"]) == (18, 20)


def test_theory_and_practical_limits(seed):
    seed()
    save([{"student_id": "s1", "theory_test_1": 20, "practical_test": 20}])
    assert student()["tests_total"] == 60
    with pytest.raises(ValueError):
        save([{"student_id": "s1", "practical_test": 20.5}])


def test_page_loaded_before_the_update_cannot_save_theory_on_the_old_scale(seed):
    db = seed()
    with pytest.raises(HTTPException) as error:
        save([{"student_id": "s1", "theory_test_1": 9}], scale=None)
    assert error.value.status_code == 409
    assert dump(db, "arabic_quarter_scores") == []


def test_middle_school_scale_is_unchanged(seed):
    db = seed(quarterly=[exams("s1", 1, theory_test_1=15)], grade=8)
    save([{"student_id": "s1", "practical_test": 20, "theory_test_2": 17}], scale=None)
    row = student()
    assert (row["theory_test_1"], row["best_theory_weighted"], row["practical_weighted"]) == (15, 17, 40)
    assert "theory_test_2_raw_max" not in dump(db, "arabic_quarter_scores")[0]


@pytest.mark.parametrize("periods", [None, 1])
def test_page_loaded_before_the_split_cannot_save_into_the_wrong_period(seed, periods):
    db = seed(quarterly=[exams("s1", 1, theory_test_1=8)])
    before = dump(db, "arabic_quarter_scores")
    for value in (19, None):
        with pytest.raises(HTTPException) as error:
            save([{"student_id": "s1", "theory_test_1": value}], periods=periods)
        assert error.value.status_code == 409
    assert dump(db, "arabic_quarter_scores") == before


def test_empty_period_says_where_the_marks_are(seed):
    seed(quarterly=[exams("s1", 2, practical_test=6)])
    payload = run(server.build_arabic_grading_payload(YEAR, 1, 1, "c1", ADMIN))
    assert [(i["semester"], i["quarter"], i["student_count"]) for i in payload["marks_elsewhere"]] == [(1, 2, 1)]


def test_saving_one_student_touches_nobody_else(seed):
    db = seed(quarterly=[exams("s1", 1, theory_test_1=8), exams("s2", 1, theory_test_1=7), exams("s1", 1, semester=2, theory_test_1=6)])
    others = [r for r in dump(db, "arabic_quarter_scores") if r["student_id"] == "s2" or r["semester"] == 2]
    save([{"student_id": "s1", "theory_test_1": 20}])
    assert [r for r in dump(db, "arabic_quarter_scores") if r["student_id"] == "s2" or r["semester"] == 2] == others


def test_score_sheet_import_uses_20_and_the_selected_period(seed):
    db = seed(quarterly=[exams("s1", 1, theory_test_1=5)])
    book = Workbook()
    for line in (["اسم الطالب", "درجة التسليم"], ["أحمد علي سالم", 17], ["بدر خالد عمر", 20]):
        book.active.append(line)
    output = io.BytesIO()
    book.save(output)
    result = run(server.import_score_sheet(
        file=UploadFile(filename="x.xlsx", file=io.BytesIO(output.getvalue())), context="arabic_theory",
        target="theory_test_1", apply=True, week_id=None, academic_year=YEAR, semester=1, quarter=2,
        class_id="c1", current_user=ADMIN,
    ))
    assert result["imported_count"] == 2
    stored = {(r["student_id"], r["quarter"]): r["theory_test_1"] for r in dump(db, "arabic_quarter_scores")}
    assert stored == {("s1", 1): 5, ("s1", 2): 17, ("s2", 2): 20}
    assert (student(quarter=1)["theory_test_1"], student(quarter=2)["theory_test_1"]) == (10, 17)


def test_exports_name_the_period_and_the_theory_maximum(seed):
    seed(quarterly=[exams("s1", 1, theory_test_1=9, practical_test=9)])
    payload = run(server.build_arabic_grading_payload(YEAR, 1, 1, "c1", ADMIN))
    sheet = load_workbook(io.BytesIO(server.generate_arabic_grades_excel(payload, "ar"))).active
    headers = [cell.value for cell in sheet[1]]
    assert sheet.title == "الفصل 1 - الفترة 1"
    assert {"الاختبار النظري 1 /20", "الاختبار النظري 2 /20", "درجة العملي /20", "المدمج (نظري + عملي) /40", "إجمالي الفترة /100"} <= set(headers)
    assert sheet.cell(2, headers.index("الاختبار النظري 1 /20") + 1).value == 18
    assert server.generate_arabic_grades_pdf(payload, "ar").startswith(b"%PDF")


def test_remedial_semester_total_adds_both_periods(seed):
    seed(
        weekly=[week("s1", 1, 5), week("s1", 10, 10), week("s2", 1, 5)],
        quarterly=[exams("s1", 1, theory_test_1=5, practical_test=5), exams("s1", 2, theory_test_1=10, practical_test=10)],
    )

    def scores(source_type, quarter=1):
        snapshot = run(server._build_remedial_fixed_snapshot(
            source_type=source_type, school_section="arabic", academic_year=YEAR, semester=1,
            quarter=quarter, class_id="c1", lang="ar", current_user=ADMIN,
        ))
        return snapshot["stats"]["scored"]
    # s2 has no second-period mark, so no semester total is invented for him.
    assert (scores("semester_total"), scores("quarter_total"), scores("quarter_total", 2)) == (1, 2, 1)
    sources = run(server.list_remedial_report_sources("arabic", YEAR, 1, 1, ADMIN))["sources"]
    assert {s["source_type"]: s["maximum"] for s in sources} == {"quarter_total": 100, "quarter_exams": 60, "semester_total": 200}


NOOR = "م\tاسم الطالب\n1\tتركي سعد فهد\n2\tأحمد علي سالم\n3\tبدر خالد عمر"


def order(names="", apply=False, file=None):
    return run(server.set_arabic_roster_order(
        academic_year=YEAR, class_id="c1", names=names, apply=apply, file=file, school_section="arabic", current_user=ADMIN,
    ))


def test_noor_order_is_previewed_then_applied_everywhere(seed):
    db = seed(quarterly=[exams("s1", 1, theory_test_1=9)])
    students_before = {r["id"]: r for r in dump(db, "students")}
    scores_before = dump(db, "arabic_quarter_scores")
    preview = order(NOOR)
    assert [item["student_id"] for item in preview["order"]] == ["s3", "s1", "s2"]
    assert all(r["sort_order"] == 100 for r in dump(db, "students"))
    assert order(NOOR, apply=True)["applied"] is True
    payload = run(server.build_arabic_grading_payload(YEAR, 1, 1, "c1", ADMIN))
    assert [r["id"] for r in payload["students"]] == ["s3", "s1", "s2"]
    weekly = run(server.get_arabic_weekly_scores(YEAR, 1, 1, 1, "c1", ADMIN))
    assert [r["id"] for r in weekly["students"]] == ["s3", "s1", "s2"]
    for row in dump(db, "students"):
        assert {**row, "sort_order": 100} == students_before[row["id"]]
    assert dump(db, "arabic_quarter_scores") == scores_before


def test_noor_spelling_differences_are_flagged_for_review(seed):
    seed(names=("فاطمة احمد العلي", "محمد سعيد الخليفه", "محمد سعيد ناصر"))
    result = order("محمد بن سعيد بن علي الخليفة\nفاطمه أحمد العلى\nطالب غير موجود هنا")
    assert [(i["student_id"], i["approximate"]) for i in result["order"]] == [("s2", True), ("s1", False)]
    assert result["unmatched_names"] == ["طالب غير موجود هنا"]
    assert [i["student_id"] for i in result["not_in_list"]] == ["s3"]


def test_noor_order_refuses_a_name_listed_twice(seed):
    db = seed()
    with pytest.raises(HTTPException) as error:
        order(NOOR + "\n4\tتركي سعد فهد", apply=True)
    assert error.value.detail == "roster_order_needs_review"
    assert all(r["sort_order"] == 100 for r in dump(db, "students"))


def test_noor_excel_list_with_report_heading_and_offset_column(seed):
    seed()
    book = Workbook()
    for line in (["المملكة العربية السعودية"], ["وزارة التعليم"], [], ["م", "اسم الطالب", None, "رقم الهوية"],
                 [1, None, "بدر خالد عمر", 1234567890], [2, None, "أحمد علي سالم", 1234567891], [3, None, "تركي سعد فهد", 1234567892]):
        book.active.append(line)
    output = io.BytesIO()
    book.save(output)
    result = order(file=UploadFile(filename="noor.xlsx", file=io.BytesIO(output.getvalue())))
    assert [i["student_id"] for i in result["order"]] == ["s2", "s1", "s3"]


def test_teacher_cannot_reorder_an_unassigned_class(seed):
    seed()
    with pytest.raises(HTTPException) as error:
        run(server.set_arabic_roster_order(
            academic_year=YEAR, class_id="c1", names=NOOR, apply=True, file=None, school_section="arabic",
            current_user={"id": "t", "role_name": "Teacher", "assigned_class_ids": []},
        ))
    assert error.value.status_code == 404


def test_diagnostic_tests_saved_in_either_quarter_stay_listed(seed):
    db = seed()
    run(db.baseline_assessments.insert_many([
        {"_id": f"b{quarter}", "id": f"b{quarter}", "title": f"T{quarter}", "school_section": "arabic", "academic_year": YEAR,
         "semester": 1, "quarter": quarter, "max_score": 10, "class_ids": ["c1"], "teacher_id": "admin", "created_at": str(quarter)}
        for quarter in (1, 2)
    ]))
    sources = run(server.list_remedial_report_sources("arabic", YEAR, 1, 1, ADMIN))["sources"]
    assert {s["source_id"] for s in sources if s["source_type"] == "baseline"} == {"b1", "b2"}


@pytest.mark.parametrize("field", ["theory_test_1", "theory_test_2", "practical_test"])
def test_every_old_mark_from_0_to_10_shows_doubled_and_can_be_corrected(seed, field):
    for step in range(21):
        old = step / 2
        db = seed(quarterly=[exams("s1", 1, **{field: old})])
        assert student()[field] == old * 2
        assert dump(db, "arabic_quarter_scores")[0][field] == old
        # Correcting it stores the new /20 mark once; it is not doubled again.
        save([{"student_id": "s1", field: 17.5}])
        assert student()[field] == 17.5
        assert len(dump(db, "arabic_quarter_scores")) == 1


def test_correcting_one_mark_leaves_the_other_old_marks_doubled(seed):
    seed(quarterly=[exams("s1", 1, theory_test_1=8, theory_test_2=8.5, practical_test=9)])
    save([{"student_id": "s1", "practical_test": 19}])
    row = student()
    assert (row["theory_test_1"], row["theory_test_2"], row["practical_test"]) == (16, 17, 19)
    assert (row["best_theory_weighted"], row["practical_weighted"], row["tests_total"]) == (17, 38, 55)


def test_startup_check_does_not_change_a_new_scale_practical(seed):
    db = seed(quarterly=[exams("s1", 1, practical_test_1=8, practical_test_2=8)])
    run(server.migrate_legacy_arabic_exam_records())
    assert student()["practical_test"] == 16
    save([{"student_id": "s1", "practical_test": 19}])
    run(server.migrate_legacy_arabic_exam_records())
    assert student()["practical_test"] == 19


def test_international_class_follows_the_classera_order(seed):
    db = seed()
    for table in (db.students, db.classes):
        run(table.update_many({}, {"$set": {"school_section": "international"}}))
    before = {r["id"]: r for r in dump(db, "students")}
    with pytest.raises(HTTPException) as error:
        order(NOOR)
    assert error.value.detail == "roster_order_class_not_found"
    run(server.set_arabic_roster_order(
        academic_year=YEAR, class_id="c1", names=NOOR, apply=True, file=None,
        school_section="international", current_user=ADMIN,
    ))
    rows = run(server.get_students(class_id="c1", school_section="international", academic_year=YEAR, week_id=None, current_user=ADMIN))
    assert [r["id"] for r in rows] == ["s3", "s1", "s2"]
    for row in dump(db, "students"):
        assert {**row, "sort_order": 100} == before[row["id"]]
