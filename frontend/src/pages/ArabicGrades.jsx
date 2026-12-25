import { useCallback, useEffect, useMemo, useState } from "react";
import { useOutletContext } from "react-router-dom";
import { AlertTriangle, Download, Save, Sparkles, TestTube2, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { api, getLocalizedApiErrorMessage } from "@/lib/api";
import { arabicPeriodLabel } from "@/lib/academicScope";
import {
  ARABIC_EXAM_FIELDS,
  ARABIC_PRIMARY_EXAM_RAW_MAX,
  calculateArabicQuarter,
  fillArabicScoreColumnWithMaximum,
  formatArabicScore,
  getArabicFieldMaximum,
  sharedArabicFieldMaximum,
} from "@/lib/arabicGrading";
import { useTranslations } from "@/lib/i18n";
import { PageHeader } from "@/components/layout/PageHeader";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { ScoreSheetImportControl } from "@/components/ScoreSheetImportControl";
import { LoadErrorCard } from "@/components/LoadErrorCard";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { StudentScoreClearButton } from "@/components/StudentScoreClearButton";

const semesterNumber = (semester) => (semester === "semester2" ? 2 : 1);

export default function ArabicGrades() {
  const { language, semester, setSemester, quarter, academicYear, classes = [], schoolSection, loadClasses } = useOutletContext();
  const t = useTranslations(language);
  const [classId, setClassId] = useState("all");
  const [searchTerm, setSearchTerm] = useState("");
  const [payload, setPayload] = useState(null);
  const [values, setValues] = useState({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [clearGradesOpen, setClearGradesOpen] = useState(false);
  const [bulkFillField, setBulkFillField] = useState(ARABIC_EXAM_FIELDS[0]);
  const [loadError, setLoadError] = useState("");
  const sem = semesterNumber(semester);
  const periodLabel = arabicPeriodLabel(t, semester);

  const loadGrades = useCallback(async () => {
    if (schoolSection !== "arabic") return;
    setLoading(true);
    setLoadError("");
    try {
      const response = await api.get("/arabic/grades", {
        params: {
          academic_year: academicYear,
          semester: sem,
          quarter,
          class_id: classId === "all" ? undefined : classId,
        },
      });
      const next = response.data;
      setPayload(next);
      setValues(
        Object.fromEntries(
          (next.students || []).map((student) => [
            student.id,
            Object.fromEntries(ARABIC_EXAM_FIELDS.map((key) => [key, student[key] ?? null])),
          ]),
        ),
      );
    } catch (error) {
      const message = getLocalizedApiErrorMessage(error, t);
      setPayload(null);
      setValues({});
      setLoadError(message);
      toast.error(message);
    } finally {
      setLoading(false);
    }
  }, [academicYear, classId, quarter, schoolSection, sem, t]);

  useEffect(() => {
    loadGrades();
  }, [loadGrades]);

  useEffect(() => {
    const refresh = () => loadGrades();
    window.addEventListener("app-refresh-data", refresh);
    return () => window.removeEventListener("app-refresh-data", refresh);
  }, [loadGrades]);

  const rows = payload?.students || [];
  const filteredRows = useMemo(() => {
    const q = searchTerm.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter((student) => (student.full_name || "").toLowerCase().includes(q));
  }, [rows, searchTerm]);
  const hasUnsavedChanges = useMemo(
    () => rows.some((student) => ARABIC_EXAM_FIELDS.some((key) => {
      const saved = student[key] === undefined ? null : student[key];
      const edited = values[student.id]?.[key] === undefined ? null : values[student.id][key];
      return saved !== edited;
    })),
    [rows, values],
  );
  // Each heading carries its maximum when every listed class shares one.
  const examLabel = (key) => t(key === "practical_test" ? "practical_mark" : key);
  const examHeading = (key) => {
    const maximum = sharedArabicFieldMaximum(key, rows);
    return maximum ? `${examLabel(key)} /${maximum}` : examLabel(key);
  };
  const metrics = useMemo(
    () => [
      [t("total_students"), payload?.total_students ?? 0],
      [t("students_with_grades"), payload?.students_with_grades ?? 0],
      [t("students_without_grades"), payload?.students_without_grades ?? 0],
      [t("completion_percentage"), `${payload?.completion_percentage ?? 0}%`],
    ],
    [payload, t],
  );
  const selectedClass = classes.find((item) => item.id === classId);
  const selectedClassStage = selectedClass?.grade == null
    ? null
    : Number(selectedClass.grade) <= 6 ? "primary" : Number(selectedClass.grade) <= 9 ? "middle" : "secondary";
  const [savingExamRawMax, setSavingExamRawMax] = useState(false);

  const setExamRawMaxOverride = async (value) => {
    if (!selectedClass) return;
    setSavingExamRawMax(true);
    try {
      await api.put(`/classes/${selectedClass.id}`, { exam_raw_max_override: Number(value) });
      toast.success(t("exam_raw_max_updated"));
      await loadClasses?.();
      await loadGrades();
    } catch (error) {
      toast.error(getLocalizedApiErrorMessage(error, t, "grades_save_failed"));
    } finally {
      setSavingExamRawMax(false);
    }
  };
  const savedGradeStudentCount = rows.filter((student) => ARABIC_EXAM_FIELDS.some((key) => student[key] != null)).length;

  const updateValue = (studentId, key, raw, max) => {
    const next = raw === "" ? null : Math.max(0, Math.min(max, Number(raw)));
    setValues((previous) => ({
      ...previous,
      [studentId]: { ...previous[studentId], [key]: Number.isFinite(next) ? next : null },
    }));
  };

  // Fills the rows currently shown, which may span every class at once when
  // "all classes" is selected. The maximum is resolved per student, so a
  // mixed-class selection still gets each student's own stage maximum.
  const fillSelectedColumnWithMaximum = () => {
    if (!filteredRows.length) return;
    const overwritesEnteredScore = filteredRows.some((student) => {
      const current = values[student.id]?.[bulkFillField];
      if (current === null || current === undefined || current === "") return false;
      return Number(current) !== getArabicFieldMaximum(bulkFillField, student);
    });
    if (
      overwritesEnteredScore
      && !window.confirm(t("fill_max_overwrite_confirm").replace("{field}", t(bulkFillField)))
    ) return;
    setValues((previous) => fillArabicScoreColumnWithMaximum(previous, filteredRows, bulkFillField));
    toast.success(
      t("fill_max_completed")
        .replace("{count}", String(filteredRows.length))
        .replace("{field}", t(bulkFillField)),
    );
  };

  const clearSelectedClassGrades = async () => {
    if (classId === "all" || !selectedClass || hasUnsavedChanges) return;
    setClearing(true);
    try {
      const response = await api.delete("/arabic/grades", {
        params: {
          academic_year: academicYear,
          semester: sem,
          quarter,
          class_id: classId,
        },
      });
      toast.success(
        t("clear_arabic_class_grades_done")
          .replace("{count}", String(response.data?.grades_deleted || 0))
          .replace("{class}", response.data?.class_name || selectedClass.name),
      );
      setClearGradesOpen(false);
      window.dispatchEvent(new CustomEvent("students-updated"));
      await loadGrades();
    } catch (error) {
      toast.error(getLocalizedApiErrorMessage(error, t, "clear_arabic_class_grades_failed"));
    } finally {
      setClearing(false);
    }
  };

  const save = async () => {
    // Send only what was edited, so saving can never rewrite a mark nobody touched.
    const updates = rows.flatMap((student) => {
      const edited = ARABIC_EXAM_FIELDS.filter(
        (key) => (values[student.id]?.[key] ?? null) !== (student[key] ?? null),
      );
      return edited.length
        ? [{ student_id: student.id, ...Object.fromEntries(edited.map((key) => [key, values[student.id]?.[key] ?? null])) }]
        : [];
    });
    if (!updates.length) {
      toast.success(t("grades_saved"));
      return;
    }
    setSaving(true);
    try {
      await api.post("/arabic/grades/bulk", {
        academic_year: academicYear,
        semester: sem,
        quarter,
        primary_exam_raw_max: ARABIC_PRIMARY_EXAM_RAW_MAX,
        updates,
      });
      toast.success(t("grades_saved"));
      window.dispatchEvent(new CustomEvent("students-updated"));
      await loadGrades();
    } catch (error) {
      toast.error(getLocalizedApiErrorMessage(error, t, "grades_save_failed"));
    } finally {
      setSaving(false);
    }
  };

  const clearStudentGrades = async (student) => {
    if (!window.confirm(t("clear_student_scores_confirm").replace("{student}", student.full_name || ""))) return;
    try {
      await api.post("/arabic/grades/bulk", {
        academic_year: academicYear,
        semester: sem,
        quarter,
        updates: [{
          student_id: student.id,
          theory_test_1: null,
          theory_test_2: null,
          practical_test: null,
        }],
      });
      setValues((previous) => ({
        ...previous,
        [student.id]: { theory_test_1: null, theory_test_2: null, practical_test: null },
      }));
      toast.success(t("student_scores_cleared"));
      window.dispatchEvent(new CustomEvent("students-updated"));
    } catch (error) {
      toast.error(getLocalizedApiErrorMessage(error, t, "grades_save_failed"));
    }
  };

  const download = async (format) => {
    try {
      const response = await api.get("/arabic/reports/export", {
        params: {
          academic_year: academicYear,
          semester: sem,
          quarter,
          class_id: classId === "all" ? undefined : classId,
          format,
          lang: language,
        },
        responseType: "blob",
      });
      const url = URL.createObjectURL(response.data);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `arabic-section-${academicYear}-period${sem}.${format === "excel" ? "xlsx" : "pdf"}`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch {
      toast.error(t("export_failed"));
    }
  };

  return (
    <div className="space-y-6" data-testid="arabic-grades-page">
      <PageHeader
        title={t("arabic_quarter_grades")}
        eyebrow={`${t("arabic_section")} · ${academicYear} · ${periodLabel}`}
        description={t("arabic_grading_description")}
        badges={[`${t("continuous_assessment")} /40`, `${t("tests_total")} /60`, `${t("quarter_total_100")}`]}
        testIdPrefix="arabic-grades"
        action={
          <div className="flex flex-wrap gap-2">
            <Button variant="secondary" onClick={() => download("pdf")}><Download className="me-2 h-4 w-4" />PDF</Button>
            <Button variant="secondary" onClick={() => download("excel")}><Download className="me-2 h-4 w-4" />Excel</Button>
            <Button onClick={save} disabled={saving || loading || !rows.length} className="active-glow"><Save className="me-2 h-4 w-4" />{t("save_grades")}</Button>
          </div>
        }
      />

      {loadError ? <LoadErrorCard message={loadError} onRetry={loadGrades} t={t} testId="arabic-grades-load-error" /> : <>

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4 animate-stagger">
        {metrics.map(([label, value]) => (
          <Card key={label} className="premium-active-card card-hover">
            <CardContent className="pt-6"><p className="text-sm text-muted-foreground">{label}</p><p className="mt-2 text-3xl font-bold">{value}</p></CardContent>
          </Card>
        ))}
      </div>

      <Card>
        <CardHeader className="gap-4 md:flex-row md:items-center md:justify-between">
          <div><CardTitle>{t("test_completion")}</CardTitle><p className="mt-1 text-sm text-muted-foreground">{t("arabic_continuous_managed_weekly")}</p></div>
          <div className="flex w-full flex-col gap-2 sm:flex-row md:w-auto">
            <Input
              placeholder={t("search_students")}
              value={searchTerm}
              onChange={(event) => setSearchTerm(event.target.value)}
              className="w-full md:w-56"
              data-testid="arabic-grades-search"
            />
            <Select value={classId} onValueChange={setClassId}>
              <SelectTrigger className="w-full md:w-64" data-testid="arabic-grades-class-filter"><SelectValue /></SelectTrigger>
              <SelectContent><SelectItem value="all">{t("all_classes")}</SelectItem>{classes.map((item) => <SelectItem key={item.id} value={item.id}>{item.name}</SelectItem>)}</SelectContent>
            </Select>
            {selectedClass && selectedClassStage && selectedClassStage !== "primary" && (
              <Select
                value={String(selectedClass.exam_raw_max_override ?? 20)}
                onValueChange={setExamRawMaxOverride}
                disabled={savingExamRawMax}
              >
                <SelectTrigger className="w-full md:w-56" data-testid="arabic-grades-exam-raw-max">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="15">{t("exam_raw_max_of")} 15</SelectItem>
                  <SelectItem value="20">{t("exam_raw_max_of")} 20</SelectItem>
                </SelectContent>
              </Select>
            )}
          </div>
        </CardHeader>
        <CardContent>
          <Progress value={payload?.completion_percentage || 0} className="h-3" />
          <div className="mt-4 grid gap-3 sm:grid-cols-3">
            {ARABIC_EXAM_FIELDS.map((key) => {
              const item = payload?.test_completion?.[key] || {};
              return <div key={key} className="rounded-xl border bg-muted/25 p-3"><p className="font-medium">{t(key)}</p><p className="mt-1 text-sm text-emerald-600">{t("tested")}: {item.completed || 0}</p><p className="text-sm text-rose-600">{t("not_tested")}: {item.missing || 0}</p></div>;
            })}
          </div>
          {(payload?.marks_elsewhere?.length || 0) > 0 && (
            <div className="mt-4 rounded-xl border-2 border-amber-400 bg-amber-50 p-4 text-sm text-amber-950 dark:border-amber-600 dark:bg-amber-950/40 dark:text-amber-100" data-testid="arabic-grades-empty-scope">
              <p className="font-semibold">{t("empty_term_title").replace("{term}", periodLabel)}</p>
              <p className="mt-1">{t("empty_term_hint")}</p>
              <div className="mt-3 flex flex-wrap gap-2">
                {payload.marks_elsewhere.map((scope) => (
                  <Button
                    key={scope.semester}
                    size="sm"
                    variant="secondary"
                    data-testid={`arabic-grades-goto-${scope.semester}`}
                    onClick={() => setSemester(`semester${scope.semester}`)}
                  >
                    {t("empty_term_goto")
                      .replace("{term}", arabicPeriodLabel(t, scope.semester))
                      .replace("{count}", String(scope.student_count))}
                  </Button>
                ))}
              </div>
            </div>
          )}
          {(payload?.exam_conflicts?.length || 0) > 0 && (
            <div className="mt-4 rounded-xl border-2 border-amber-400 bg-amber-50 p-4 text-sm text-amber-950 dark:border-amber-600 dark:bg-amber-950/40 dark:text-amber-100" data-testid="arabic-grades-conflicts">
              <p className="font-semibold">{t("arabic_exam_conflicts_title")}: {payload.exam_conflicts.length}</p>
              <p className="mt-1">{t("arabic_exam_conflicts_hint")}</p>
              <p className="mt-1">{payload.exam_conflicts.map((item) => `${item.full_name} (${item.class_name}): ${item.fields.map((field) => t(field)).join("، ")}`).join(" · ")}</p>
            </div>
          )}
          {(payload?.migration?.manual_review_count || 0) > 0 && (
            <div className="mt-4 rounded-xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-100">
              <p className="font-semibold">{t("legacy_grades_manual_review")}: {payload.migration.manual_review_count}</p>
              <p className="mt-1">{payload.migration.manual_review_students.map((student) => `${student.full_name} (${student.class_name})`).join(", ")}</p>
            </div>
          )}
        </CardContent>
      </Card>

      <Card data-testid="arabic-grades-import-card">
        <CardContent className="space-y-3 pt-6">
          <div className="flex flex-wrap items-end justify-end gap-3">
            <ScoreSheetImportControl
              t={t}
              endpoint="/score-sheet/import"
              params={{
                context: "arabic_theory",
                academic_year: academicYear,
                semester: sem,
                quarter,
                class_id: classId === "all" ? undefined : classId,
              }}
              targets={[
                { value: "theory_test_1", label: examHeading("theory_test_1") },
                { value: "theory_test_2", label: examHeading("theory_test_2") },
              ]}
              disabled={saving || loading || !rows.length || hasUnsavedChanges}
              onImported={async () => {
                window.dispatchEvent(new CustomEvent("students-updated"));
                await loadGrades();
              }}
              testIdPrefix="arabic-grades-score-import"
            />
          </div>
          <p className="text-sm text-muted-foreground">{t("score_sheet_attempt_hint")}</p>
          {hasUnsavedChanges && <p className="text-sm text-amber-600">{t("score_sheet_save_first")}</p>}
        </CardContent>
      </Card>

      <Card data-testid="arabic-bulk-grade-tools">
        <CardContent className="flex flex-col gap-4 pt-6 lg:flex-row lg:items-end lg:justify-between">
          <div className="space-y-1">
            <p className="font-semibold">{t("bulk_grade_tools")}</p>
            <p className="max-w-3xl text-sm text-muted-foreground">{t("bulk_grade_tools_hint")}</p>
            {classId === "all" && <p className="text-sm text-amber-600" data-testid="arabic-bulk-grade-class-required">{t("bulk_grade_class_required")}</p>}
          </div>
          <div className="flex w-full flex-col gap-2 sm:flex-row lg:w-auto">
            <Select value={bulkFillField} onValueChange={setBulkFillField}>
              <SelectTrigger className="w-full sm:w-64" data-testid="arabic-bulk-grade-field"><SelectValue placeholder={t("bulk_grade_select_field")} /></SelectTrigger>
              <SelectContent>
                {ARABIC_EXAM_FIELDS.map((key) => <SelectItem key={key} value={key}>{t(key)}</SelectItem>)}
              </SelectContent>
            </Select>
            <Button
              variant="secondary"
              onClick={fillSelectedColumnWithMaximum}
              disabled={saving || loading || !rows.length}
              data-testid="arabic-fill-max-column"
            >
              <Sparkles className="me-2 h-4 w-4" />{t("fill_max_for_class")}
            </Button>
            <Button
              variant="destructive"
              onClick={() => setClearGradesOpen(true)}
              disabled={saving || clearing || loading || !rows.length || classId === "all" || hasUnsavedChanges}
              data-testid="arabic-clear-class-grades"
            >
              <Trash2 className="me-2 h-4 w-4" />{t("clear_arabic_class_grades")}
            </Button>
          </div>
          {hasUnsavedChanges && <p className="text-sm font-medium text-amber-600 lg:basis-full" data-testid="arabic-clear-save-first">{t("clear_arabic_class_grades_save_first")}</p>}
        </CardContent>
      </Card>

      <Card noHoverPop>
        <CardContent className="p-0">
          <p className="border-b p-4 text-sm text-muted-foreground" data-testid="arabic-tests-breakdown">{t("arabic_tests_breakdown")}</p>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[1220px] text-sm">
              <thead className="bg-[#10162A] text-white"><tr><th className="sticky start-0 z-10 bg-[#10162A] p-3 text-start">{t("student")}</th><th className="p-3 text-start">{t("class")}</th><th className="p-3 text-center">{t("continuous_assessment")} /40</th>{ARABIC_EXAM_FIELDS.map((key) => <th key={key} className="p-3 text-center">{examHeading(key)}</th>)}<th className="p-3 text-center">{t("best_theory")} /20</th><th className="p-3 text-center">{t("practical_weighted")} /40</th><th className="p-3 text-center">/60</th><th className="p-3 text-center">/100</th><th className="p-3 text-center">{t("actions")}</th></tr></thead>
              <tbody>
                {filteredRows.map((student) => {
                  const current = values[student.id] || {};
                  const calculated = calculateArabicQuarter(current, student.exam_raw_max, student.continuous_total);
                  return <tr key={student.id} className="border-b transition-colors hover:bg-cyan-50/50 dark:hover:bg-cyan-950/10"><td className="sticky start-0 bg-background p-3 font-semibold">{student.full_name}</td><td className="p-3"><p>{student.class_name}</p><p className="text-xs text-muted-foreground">{t(student.educational_stage)}</p></td><td className="p-3 text-center"><p className="text-lg font-bold text-violet-700 dark:text-violet-300">{formatArabicScore(student.continuous_total)}</p><p className="text-xs text-muted-foreground">{t("arabic_weekly_average_hint").replace("{count}", String(student.weeks_with_scores || 0))}</p></td>{ARABIC_EXAM_FIELDS.map((key) => <td key={key} className="p-2"><div className="flex items-center gap-1"><Input type="number" min="0" max={getArabicFieldMaximum(key, student)} step="0.5" value={current[key] ?? ""} onChange={(event) => updateValue(student.id, key, event.target.value, getArabicFieldMaximum(key, student))} className={current[key] !== null && current[key] !== undefined ? "border-emerald-400/60 shadow-[0_0_12px_rgba(16,185,129,0.12)]" : ""} aria-label={`${student.full_name} ${t(key)}`} /><span className="text-xs text-muted-foreground">/{getArabicFieldMaximum(key, student)}</span></div></td>)}<td className="p-3 text-center font-semibold">{formatArabicScore(calculated.bestTheoryWeighted)}</td><td className="p-3 text-center font-semibold">{formatArabicScore(calculated.practicalWeighted)}</td><td className="p-3 text-center font-semibold">{formatArabicScore(calculated.testsTotal)}</td><td className="p-3 text-center text-lg font-bold text-cyan-700 dark:text-cyan-300">{formatArabicScore(calculated.quarterTotal)}</td><td className="p-3 text-center"><StudentScoreClearButton t={t} studentName={student.full_name} onClear={() => clearStudentGrades(student)} testId={`arabic-grades-clear-student-${student.id}`} /></td></tr>;
                })}
              </tbody>
            </table>
          </div>
          {!loading && !filteredRows.length && <div className="p-10 text-center text-muted-foreground"><TestTube2 className="mx-auto mb-3 h-8 w-8" />{t("no_data")}</div>}
        </CardContent>
      </Card>
      <Dialog open={clearGradesOpen} onOpenChange={setClearGradesOpen}>
        <DialogContent data-testid="arabic-clear-class-grades-dialog">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-destructive"><AlertTriangle className="h-5 w-5" />{t("clear_arabic_class_grades")}</DialogTitle>
            <DialogDescription>
              {t("clear_arabic_class_grades_confirm")
                .replace("{count}", String(savedGradeStudentCount))
                .replace("{class}", selectedClass?.name || "")
                .replace("{period}", periodLabel)}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setClearGradesOpen(false)} disabled={clearing}>{t("cancel")}</Button>
            <Button variant="destructive" onClick={clearSelectedClassGrades} disabled={clearing} data-testid="arabic-clear-class-grades-confirm">
              {clearing ? `${t("loading")}…` : t("clear_arabic_class_grades")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      </>}
    </div>
  );
}
