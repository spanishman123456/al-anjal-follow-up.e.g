import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { api } from "../../lib/api";

jest.mock("../../lib/api", () => ({ api: { post: jest.fn() }, getLocalizedApiErrorMessage: jest.fn(() => "failed") }));
jest.mock("sonner", () => ({ toast: { success: jest.fn(), error: jest.fn() } }));
jest.mock("../ui/button", () => ({ Button: ({ children, ...props }) => <button {...props}>{children}</button> }));
jest.mock("../ui/dialog", () => {
  const Pass = ({ children }) => <div>{children}</div>;
  return { Dialog: Pass, DialogContent: Pass, DialogDescription: Pass, DialogFooter: Pass, DialogHeader: Pass, DialogTitle: Pass };
});

const { NoorOrderDialog } = require("./NoorOrderDialog");

const preview = {
  listed_count: 2, matched_count: 2, unmatched_names: [], ambiguous_names: [], duplicate_names: [], not_in_list: [],
  order: [
    { student_id: "s2", full_name: "بدر خالد", listed_name: "بدر خالد", approximate: false },
    { student_id: "s1", full_name: "احمد علي", listed_name: "أحمد بن علي", approximate: true },
  ],
};

describe("Noor order dialog", () => {
  let container;
  let root;
  const onApplied = jest.fn();
  const onOpenChange = jest.fn();

  beforeEach(async () => {
    jest.clearAllMocks();
    global.IS_REACT_ACT_ENVIRONMENT = true;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => root.render(
      <NoorOrderDialog open onOpenChange={onOpenChange} t={(key) => key} academicYear="2026-2027" classId="c4a" className="رابع أ" onApplied={onApplied} />,
    ));
    const text = container.querySelector("textarea");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(text, "بدر خالد\nأحمد بن علي");
      text.dispatchEvent(new Event("input", { bubbles: true }));
    });
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    delete global.IS_REACT_ACT_ENVIRONMENT;
  });

  const click = (id) => act(async () => container.querySelector(`[data-testid="${id}"]`).click());

  it("previews first and writes only after confirmation", async () => {
    api.post.mockResolvedValue({ data: preview });
    expect(container.querySelector('[data-testid="noor-order-apply"]')).toBeNull();
    await click("noor-order-preview-button");
    expect(api.post.mock.calls[0][0]).toBe("/arabic/roster-order");
    expect(api.post.mock.calls[0][1].get("apply")).toBe("false");
    expect(container.textContent).toContain("أحمد بن علي ← احمد علي");
    expect(onApplied).not.toHaveBeenCalled();
    await click("noor-order-apply");
    expect(api.post.mock.calls[1][1].get("apply")).toBe("true");
    expect(onApplied).toHaveBeenCalledTimes(1);
  });

  it("does not offer to apply a list with repeated names", async () => {
    api.post.mockResolvedValue({ data: { ...preview, duplicate_names: ["بدر خالد"] } });
    await click("noor-order-preview-button");
    expect(container.querySelector('[data-testid="noor-order-apply"]')).toBeNull();
  });
});
