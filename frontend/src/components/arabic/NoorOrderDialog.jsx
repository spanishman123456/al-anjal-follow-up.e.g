import { useEffect, useRef, useState } from "react";
import { Upload } from "lucide-react";
import { toast } from "sonner";
import { api, getLocalizedApiErrorMessage } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";

function NameNotice({ title, names }) {
  if (!names.length) return null;
  return (
    <div className="rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-100">
      <p className="font-semibold">{title}: {names.length}</p>
      <ul className="mt-1 list-disc ps-5">{names.map((name, index) => <li key={`${name}-${index}`}>{name}</li>)}</ul>
    </div>
  );
}

/** Copies the order of a Noor class list to one class. The server only writes the position. */
export function NoorOrderDialog({ open, onOpenChange, t, academicYear, classId, className, onApplied }) {
  const [text, setText] = useState("");
  const [file, setFile] = useState(null);
  const [preview, setPreview] = useState(null);
  const [busy, setBusy] = useState(false);
  const fileRef = useRef(null);

  useEffect(() => {
    setText("");
    setFile(null);
    setPreview(null);
  }, [open, classId]);

  const send = async (apply) => {
    const form = new FormData();
    form.append("academic_year", academicYear);
    form.append("class_id", classId);
    form.append("apply", String(apply));
    if (file) form.append("file", file);
    else form.append("names", text);
    return (await api.post("/arabic/roster-order", form, { headers: { "Content-Type": "multipart/form-data" } })).data;
  };

  const run = async (apply) => {
    setBusy(true);
    try {
      const result = await send(apply);
      if (!apply) {
        setPreview(result);
        return;
      }
      toast.success(t("noor_order_done").replace("{class}", className));
      onOpenChange(false);
      await onApplied?.();
    } catch (error) {
      toast.error(getLocalizedApiErrorMessage(error, t, "noor_order_failed"));
    } finally {
      setBusy(false);
    }
  };

  const repeated = [...(preview?.duplicate_names || []), ...(preview?.ambiguous_names || [])];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] overflow-y-auto" data-testid="noor-order-dialog">
        <DialogHeader>
          <DialogTitle>{t("noor_order_title")} — {className}</DialogTitle>
          <DialogDescription>{t("noor_order_hint")}</DialogDescription>
        </DialogHeader>
        <div className="grid gap-3">
          <textarea
            dir="auto"
            rows={7}
            value={file ? "" : text}
            disabled={Boolean(file) || busy}
            onChange={(event) => { setText(event.target.value); setPreview(null); }}
            placeholder={t("noor_order_placeholder")}
            aria-label={t("noor_order_placeholder")}
            className="w-full rounded-xl border bg-background p-3 text-sm"
            data-testid="noor-order-text"
          />
          <input
            ref={fileRef}
            type="file"
            accept=".xlsx,.xls,.csv"
            className="hidden"
            data-testid="noor-order-file"
            onChange={(event) => { setFile(event.target.files?.[0] || null); setPreview(null); event.target.value = ""; }}
          />
          <Button variant="outline" disabled={busy} onClick={() => (file ? (setFile(null), setPreview(null)) : fileRef.current?.click())}>
            <Upload className="me-2 h-4 w-4" />{file ? `${file.name} ×` : t("noor_order_file")}
          </Button>
          {preview && (
            <div className="grid gap-3" data-testid="noor-order-preview">
              <p className="font-semibold">
                {t("noor_order_matched").replace("{matched}", String(preview.matched_count)).replace("{listed}", String(preview.listed_count))}
              </p>
              <NameNotice title={t("noor_order_repeated")} names={repeated} />
              <NameNotice title={t("noor_order_approximate")} names={preview.order.filter((item) => item.approximate).map((item) => `${item.listed_name} ← ${item.full_name}`)} />
              <NameNotice title={t("noor_order_unmatched")} names={preview.unmatched_names} />
              <NameNotice title={t("noor_order_missing")} names={preview.not_in_list.map((item) => item.full_name)} />
              <ol className="max-h-56 list-decimal overflow-y-auto rounded-xl border p-3 ps-9 text-sm">
                {preview.order.map((item) => <li key={item.student_id}>{item.full_name}</li>)}
              </ol>
            </div>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={busy}>{t("cancel")}</Button>
          {preview && preview.matched_count > 0 && !repeated.length ? (
            <Button onClick={() => run(true)} disabled={busy} data-testid="noor-order-apply">{t("noor_order_apply")}</Button>
          ) : (
            <Button onClick={() => run(false)} disabled={busy || (!file && !text.trim())} data-testid="noor-order-preview-button">{t("noor_order_preview")}</Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
